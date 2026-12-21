"""Loopback OpenCode frontend gateway for plain Forge chat prompts."""
import argparse
from hmac import compare_digest
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import select
import socket
import threading
from urllib.parse import unquote, urlsplit
import uuid

from .__main__ import send
from .relay import AGENT, MESSAGE_ID, MODEL, PROVIDER, SESSION_ID, prompt_receipt, stream
from .workflow import record

SESSION_ROUTE = re.compile(r"^/api/session/(ses_[A-Za-z0-9]+)/(.*)$")
HOPS = {"connection", "proxy-connection", "keep-alive", "proxy-authenticate",
        "proxy-authorization", "te", "trailer", "transfer-encoding", "upgrade"}


def end_to_end(headers):
    excluded = HOPS | {token.strip().lower() for name, value in headers
                       if name.lower() == "connection" for token in value.split(",")}
    return [(name, value) for name, value in headers if name.lower() not in excluded]


class Gateway(ThreadingHTTPServer):
    def __init__(self, port, upstream_port, state, status_secret):
        if port == upstream_port:
            raise ValueError("Gateway and OpenCode must use distinct loopback ports.")
        if len(status_secret) < 24 or not status_secret.isascii():
            raise ValueError("Set a private FORGE_STATUS_SECRET shared with dedicated OpenCode.")
        self.status_secret = status_secret
        self.state = state
        self.upstream_port = upstream_port
        self.forge_socket = state / "forge.sock"
        self.admissions = threading.Lock()
        super().__init__(("127.0.0.1", port), Proxy)


class Proxy(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        # Native pairing URLs can contain one-time tokens.
        pass

    def send_response(self, code, message=None):
        self.response_started = True
        super().send_response(code, message)

    def reply(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        if self.headers.get("Origin") == "oc://renderer":
            self.send_header("Access-Control-Allow-Origin", "oc://renderer")
            self.send_header("Access-Control-Allow-Credentials", "true")
        self.end_headers()
        self.wfile.write(data)

    def upstream(self, method=None, path=None, body=None):
        connection = HTTPConnection("127.0.0.1", self.server.upstream_port, timeout=90)
        headers = {name: value for name, value in end_to_end(self.headers.items())
                   if name.lower() not in ("content-length", "accept-encoding")}
        if body is not None:
            headers["Content-Length"] = str(len(body))
        try:
            connection.request(method or self.command, path or self.path, body, headers)
            return connection, connection.getresponse()
        except Exception:
            connection.close()
            raise

    def forward(self, connection, response):
        try:
            headers = end_to_end(response.getheaders())
            has_body = self.command != "HEAD" and response.status not in (204, 304)
            chunked = has_body and not any(name.lower() == "content-length" for name, _ in headers)
            self.send_response(response.status)
            for name, value in headers:
                if name.lower() not in ("server", "date"):
                    self.send_header(name, value)
            if chunked:
                self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            if has_body:
                while data := response.read1(65_536):
                    self.wfile.write(f"{len(data):X}\r\n".encode() + data + b"\r\n" if chunked else data)
                    self.wfile.flush()
                if chunked:
                    self.wfile.write(b"0\r\n\r\n")
        finally:
            connection.close()

    def authenticated(self, session):
        connection, response = self.upstream("GET", f"/api/session/{session}")
        if response.status != 200:
            self.forward(connection, response)
            return False
        try:
            return json.loads(response.read(200_000))["data"]
        finally:
            connection.close()

    def native_json(self, method, path, payload):
        connection, response = self.upstream(method, path, json.dumps(payload).encode())
        try:
            return response.status in (200, 204)
        finally:
            connection.close()

    def select_display(self, session, message, record):
        endpoint = f"/api/session/{session}"
        model = {"providerID": PROVIDER, "id": MODEL}
        metadata = {**(record.get("metadata") or {}), "forgeDisplayMessage": message}
        if (not self.native_json("POST", endpoint + "/agent", {"agent": AGENT})
                or not self.native_json("POST", endpoint + "/model", {"model": model})
                or not self.native_json("PATCH", endpoint, {"metadata": metadata})):
            return False
        selected = self.authenticated(session)
        return (selected and selected.get("agent") == AGENT
                and all(selected.get("model", {}).get(key) == value for key, value in model.items()))

    def display(self, raw):
        supplied = self.headers.get("X-Forge-Status-Key", "")
        session = self.headers.get("X-Forge-Session", "")
        message = self.headers.get("X-Forge-Message", "")
        if not supplied.isascii() or not compare_digest(supplied, self.server.status_secret):
            self.reply(401, {"error": "Forge status authentication failed."})
            return
        if not SESSION_ID.fullmatch(session) or not MESSAGE_ID.fullmatch(message):
            self.reply(400, {"error": "The stream needs an authenticated Forge session and message."})
            return
        if json.loads(raw or b"{}").get("model") != MODEL:
            self.reply(400, {"error": "Unknown Forge status model."})
            return
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        for part in stream(self.server.state, session, message):
            self.wfile.write(part)
            self.wfile.flush()

    def ship_command_ack(self, status=None):
        self.send_response(204)
        if self.headers.get("Origin") == "oc://renderer":
            self.send_header("Access-Control-Allow-Origin", "oc://renderer")
            self.send_header("Access-Control-Allow-Credentials", "true")
        if status:
            self.send_header("X-Forge-Status", status)
        self.end_headers()

    def ship_command(self, session, request):
        arguments = request.get("text", "")
        if not isinstance(arguments, str):
            raise ValueError("Ship arguments must be text.")
        action, *rest = arguments.split() or ["preview"]
        limit = 2 if action == "accept" else 1
        if (action not in {"preview", "status", "resume", "cancel", "accept"} or len(rest) > limit
                or (action == "accept" and not rest)):
            raise ValueError("Use /ship, /ship status, /ship resume, /ship cancel, or /ship accept <head>.")
        shipment = {"action": f"ship-{action}", "session": session}
        if action == "accept":
            shipment["head"] = rest.pop(0)
        if rest:
            shipment["run_id"] = rest[0]
        text = "/ship" + (" " + arguments.strip() if arguments.strip() else "")
        self.submit(session, {**request, "text": text}, shipment=shipment)

    def submit(self, session, request, *, shipment=None):
        text = request.get("text")
        if (not isinstance(text, str) or not text.strip()
                or any(request.get(field) for field in ("files", "agents", "skills"))):
            raise ValueError("Send plain task text. Attachments and agent mentions are outside this pilot.")
        message = request.get("id") or "msg_" + uuid.uuid4().hex
        if not isinstance(message, str) or not MESSAGE_ID.fullmatch(message):
            raise ValueError("Invalid user message ID.")
        claim = {"session": session, "message_id": message, "goal": text}
        request.pop("name", None)
        request.update(id=message, resume=True, delivery="queue")
        with self.server.admissions:
            session_info = self.authenticated(session)
            if not session_info:
                return
            receipt = prompt_receipt(self.server.state, session, message)
            if shipment is not None and receipt.exists():
                if json.loads(receipt.read_text()).get("command") != text:
                    raise ValueError("This message ID belongs to a different prompt.")
                self.ship_command_ack()
                return
            ready = ({"status": "READY"} if shipment is not None else
                     send(self.server.forge_socket, {"action": "check-prompt", **claim}))
            if "error" in ready:
                self.reply(409, {"message": ready["error"]})
                return
            if ready.get("status") == "READY":
                timing = session_info.get("time", {})
                if (timing.get("busy") or 0) > (timing.get("idle") or 0):
                    if shipment and shipment["action"] in {"ship-status", "ship-cancel"}:
                        # The running chat turn already shows progress and will show cancellation.
                        result = send(self.server.forge_socket, shipment)
                        if "error" in result:
                            self.reply(409, {"message": result["error"]})
                        else:
                            self.ship_command_ack(result["status"])
                    else:
                        self.reply(409, {"message": "Wait for the current Forge chat turn to finish."})
                    return
                if not self.select_display(session, message, session_info):
                    if not self.response_started:
                        self.reply(409, {"message": "The dedicated OpenCode status route is unavailable."})
                    return
            connection, response = self.upstream(path=f"/api/session/{session}/prompt",
                                                 body=json.dumps(request).encode())
            try:
                if response.status != 200:
                    self.forward(connection, response)
                    return
                admitted = json.loads(response.read(200_000))
                admitted_headers = response.getheaders()
            finally:
                connection.close()
            if admitted.get("data", {}).get("id") != message:
                self.reply(502, {"message": "OpenCode did not confirm the requested prompt ID."})
                return
            if shipment is not None:
                try:
                    result = send(self.server.forge_socket, {**shipment, "chat_message": message})
                except OSError:
                    result = {"error": "Forge did not acknowledge the command. Check shipment status before retrying."}
                receipt.parent.mkdir(mode=0o700, exist_ok=True)
                record(receipt, {"command": text, "shipment": result})
                self.send_response(204)
                for name, value in end_to_end(admitted_headers):
                    if name.lower().startswith("access-control-"):
                        self.send_header(name, value)
                self.end_headers()
                return
            result = send(self.server.forge_socket, {"action": "run-prompt", **claim})
        if "error" in result:
            self.reply(409, {"message": f"Forge did not start: {result['error']}"})
            return
        data = json.dumps(admitted).encode()
        self.send_response(200)
        for name, value in end_to_end(admitted_headers):
            if name.lower() not in ("content-length", "content-encoding", "server", "date"):
                self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Forge-Run", result["id"])
        self.end_headers()
        self.wfile.write(data)

    def interrupt(self, session):
        if not self.authenticated(session):
            return
        stopped = send(self.server.forge_socket, {"action": "cancel", "session": session})
        shipping = send(self.server.forge_socket, {"action": "ship-cancel", "session": session})
        cancelled = stopped.get("cancellation_requested") or shipping.get("status") == "CANCELLING"
        connection, response = self.upstream(body=b'{"resume":false}')
        if response.status == 200 and cancelled:
            connection.close()
            self.reply(200, {"interrupted": True})
        else:
            self.forward(connection, response)

    def upgrade(self):
        # Preserve the upstream's own authenticated WebSocket handshake.
        self.close_connection = True
        with socket.create_connection(("127.0.0.1", self.server.upstream_port), timeout=8) as upstream:
            lines = [self.requestline, *(f"{name}: {value}" for name, value in self.headers.items()), "", ""]
            upstream.sendall("\r\n".join(lines).encode("latin-1"))
            handshake = bytearray()
            while b"\r\n\r\n" not in handshake and len(handshake) <= 32_768:
                part = upstream.recv(4096)
                if not part:
                    return
                handshake.extend(part)
            self.connection.sendall(handshake)
            self.response_started = True
            if not re.match(rb"HTTP/1\.[01] 101 ", handshake):
                return
            upstream.settimeout(30)
            while True:
                ready, _, _ = select.select([self.connection, upstream], [], [], 60)
                for origin in ready:
                    data = origin.recv(65_536)
                    if not data:
                        return
                    peer = upstream if origin is self.connection else self.connection
                    peer.sendall(data)

    def route(self):
        path = urlsplit(self.path)
        if path.scheme or path.netloc or not path.path.startswith("/"):
            raise ValueError("Use a relative OpenCode endpoint.")
        decoded = unquote(path.path).rstrip("/") or "/"
        if ("//" in decoded or any(segment in (".", "..") for segment in decoded.split("/"))
                or "\\" in decoded or "%" in decoded):
            raise ValueError("Use a canonical OpenCode endpoint.")
        if self.headers.get("Upgrade", "").lower() == "websocket" and self.command == "GET":
            if not re.fullmatch(r"/api/(?:pty|experimental/persistent-pty)/[A-Za-z0-9_-]+/connect", decoded):
                raise ValueError("Only native terminal endpoints can upgrade this connection.")
            self.upgrade()
            return
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) > 1 or self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            raise ValueError("Ambiguous request framing.")
        size = int(lengths[0]) if lengths else 0
        if not 0 <= size <= 16 * 1024 * 1024:
            self.close_connection = True
            raise ValueError("Request is too large.")
        raw = self.rfile.read(size) if size else None
        if self.command == "POST" and decoded == "/forge-status/v1/chat/completions":
            self.display(raw)
            return
        target = SESSION_ROUTE.fullmatch(decoded)
        if target:
            session, action = target.groups()
            if self.command == "POST":
                if action == "prompt":
                    self.submit(session, json.loads(raw or b"{}"))
                    return
                if action == "interrupt":
                    self.interrupt(session)
                    return
                if action == "command":
                    command = json.loads(raw or b"{}")
                    if command.get("name") == "ship":
                        self.ship_command(session, command)
                        return
                    if command.get("name") != "forge":
                        self.reply(409, {"message": "This connection supports Forge workflow commands."})
                        return
                if action in ("synthetic", "compact", "shell", "revert/commit"):
                    self.reply(409, {"message": "Use the Forge workflow on this connection."})
                    return
            if self.command == "PATCH" and action.startswith("inbox/"):
                self.reply(409, {"message": "OpenCode cannot steer queued native prompts on this connection."})
                return
        if self.command == "POST" and re.fullmatch(r"/api/experimental/session/ses_[A-Za-z0-9]+/skill", decoded):
            self.reply(409, {"message": "Use the Forge workflow on this connection."})
            return
        self.forward(*self.upstream(body=raw))

    def handle_route(self):
        self.response_started = False
        try:
            self.route()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except (OSError, HTTPException, ValueError, TypeError, AttributeError) as error:
            if self.response_started:
                self.close_connection = True
            elif isinstance(error, (OSError, HTTPException)):
                self.reply(503, {"message": "The loopback OpenCode or Forge service is unavailable."})
            else:
                self.reply(400, {"message": str(error)})

    do_GET = do_HEAD = do_OPTIONS = do_POST = do_PUT = do_PATCH = do_DELETE = handle_route


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--upstream-port", type=int, required=True)
    parser.add_argument("--state", required=True, type=Path)
    args = parser.parse_args()
    with Gateway(args.port, args.upstream_port, args.state, os.environ.get("FORGE_STATUS_SECRET", "")) as gateway:
        print(f"Forge gateway listening on http://127.0.0.1:{gateway.server_port}", flush=True)
        gateway.serve_forever()


if __name__ == "__main__":
    main()
