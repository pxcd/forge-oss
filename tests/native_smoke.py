"""Run the real OpenCode server/command/session path with a loopback fake model."""
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

from forge.__main__ import Forge, send
from forge.gateway import Gateway
from forge.opencode import Blocked, OpenCode
from test_shipping import FixtureGitHub


RESPONSES = [
    {"plan": "Set value to 2"},
    {"source": "value = 2\n"},
    {"verdict": "PASS", "requirement": "R1", "evidence": "value is 2"},
    {"verdict": "PASS", "requirement": "R1", "evidence": "the diff sets value to 2"},
]


class Model(BaseHTTPRequestHandler):
    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        payload = json.loads(raw)
        self.server.calls.append(payload)
        self.server.entered.set()
        if self.server.hold:
            self.server.release.wait(12)
        index = len(self.server.calls) - 1
        if index < len(self.server.replies):
            fields = self.server.replies[index]
        elif self.server.confirm_ship and index == len(self.server.replies):
            user = next(message["content"] for message in payload["messages"] if message["role"] == "user")
            head = re.search(r"Reviewed head: ([0-9a-f]{40})", user)[1]
            fields = {"head": head, "verdict": "PASS", "evidence": "The committed diff matches the fixture."}
        else:
            self.send_error(422)
            return
        answer = json.dumps({**fields, "handoff": "Fixture handoff."})
        event = {"id": "fixture", "object": "chat.completion.chunk", "created": 1,
                 "model": payload["model"]}
        events = [
            {**event, "choices": [{"index": 0, "delta": {"role": "assistant", "content": answer},
                                   "finish_reason": None}]},
            {**event, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]
        body = "".join("data: " + json.dumps(item) + "\n\n" for item in events) + "data: [DONE]\n\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            self.wfile.write(body.encode())
        except (BrokenPipeError, ConnectionResetError):
            if not self.server.hold:
                raise


def main(entry):
    via_gateway = entry.startswith("gateway")
    confirms = entry.endswith("-confirm")
    with tempfile.TemporaryDirectory(prefix="forge-native-", dir="/tmp") as folder:
        home = Path(folder).resolve()
        repo = home / "repo"
        repo.mkdir()
        multi = entry == "codex"
        (repo / "app.py").write_text("value = 1\n")
        if multi:
            (repo / "other.py").write_text("value = 3\n")
        if entry == "command":
            (repo / "opencode.json").write_text(json.dumps({
                "plugins": [{"package": "./repo-plugin"}],
            }))
            plugin = repo / "repo-plugin"
            plugin.mkdir()
            (plugin / "package.json").write_text(json.dumps({
                "name": "forge-fixture-repo-plugin", "type": "module", "exports": "./index.js",
            }))
            (plugin / "index.js").write_text(
                'export default {id:"forge.repo-fixture", async setup(ctx) {'
                'await ctx.session.hook("context", event => {'
                'event.system.push({type:"text",text:"FORGE_REPO_PLUGIN_LEAKED"});'
                '});}};'
            )
        if confirms:
            helper = repo / ".github/scripts/record-ai-review.py"
            helper.parent.mkdir(parents=True)
            helper.write_text("# default-branch fixture recorder\n")
        for argv in (["init", "-q", "-b", "main"], ["add", "."],
                     ["-c", "user.email=test@example.invalid", "-c", "user.name=Fixture",
                      "commit", "-qm", "base"]):
            subprocess.run(["git", "-C", str(repo), *argv], check=True)
        if entry == "ship" or (via_gateway and not confirms):
            for argv in (["switch", "-c", "work/preview"], ["remote", "add", "origin",
                                                           "https://github.com/fixture/demo.git"]):
                subprocess.run(["git", "-C", str(repo), *argv], check=True, capture_output=True)
        remote = home / "origin.git"
        if confirms:
            subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
            for argv in (["config", "user.email", "test@example.invalid"], ["config", "user.name", "Fixture"],
                         ["remote", "add", "origin", str(remote)], ["push", "origin", "main"],
                         ["switch", "-c", "work/native-ship"]):
                subprocess.run(["git", "-C", str(repo), *argv], check=True, capture_output=True)
        state = home / "forge"
        state.mkdir(mode=0o700)
        config_dir = home / "config" / "opencode"
        config_dir.mkdir(parents=True)
        with ThreadingHTTPServer(("127.0.0.1", 0), Model) as provider:
            provider.calls = []
            provider.confirm_ship = confirms
            provider.replies = list(RESPONSES)
            if multi:
                provider.replies[1] = {"edits": [
                    {"path": "app.py", "source": "value = 2\n"},
                    {"path": "other.py", "source": "value = 4\n"},
                ]}
            provider.hold = entry == "cancel"
            provider.entered = threading.Event()
            provider.release = threading.Event()
            threading.Thread(target=provider.serve_forever, daemon=True).start()
            address = f"http://127.0.0.1:{provider.server_port}/v1"
            roles = ("Cartman", "Butters", "Kyle", "Stan")
            project = Path(__file__).resolve().parents[1]
            template = json.loads((project / "opencode.example.json").read_text())
            routes = {
                role: {"providerID": "lmstudio" if role in ("Butters", "Kyle") else "fixture",
                       "id": role.lower()}
                for role in roles
            }
            agents = {
                role: {**template["agents"][role],
                       "model": routes[role]["providerID"] + "/" + role.lower()}
                for role in roles
            }
            providers = {
                name: {"name": name, "package": "@opencode/ai/providers/openai-compatible",
                       "settings": {"baseURL": address},
                       "models": {route["id"]: {"limit": {"context": 8192, "output": 1024},
                                               "capabilities": {"tools": True}}
                                  for route in routes.values() if route["providerID"] == name}}
                for name in ("fixture", "lmstudio")
            }
            status_secret = secrets.token_urlsafe()
            if via_gateway:
                gateway = Gateway(0, 1, state, status_secret)
                gateway_thread = threading.Thread(target=gateway.serve_forever, daemon=True)
                gateway_thread.start()
                agents["ForgeStatus"] = template["agents"]["ForgeStatus"]
                providers["forge-status"] = template["providers"]["forge-status"]
                providers["forge-status"]["settings"]["baseURL"] = (
                    f"http://127.0.0.1:{gateway.server_port}/forge-status/v1"
                )
            (config_dir / "opencode.json").write_text(json.dumps({
                "agents": agents,
                "plugins": [{"package": str(project / "bridge"),
                             "options": {"socket": str(state / "forge.sock")}}],
                "providers": providers,
            }))
            with socket.socket() as free:
                free.bind(("127.0.0.1", 0))
                port = free.getsockname()[1]
            if via_gateway:
                gateway.upstream_port = port
            password = secrets.token_urlsafe()
            client = OpenCode(f"http://127.0.0.1:{port}", password)
            env = {"PATH": os.environ["PATH"], "HOME": str(home),
                   "OPENCODE_SERVER_PASSWORD": password, "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
                   "FORGE_STATUS_SECRET": status_secret,
                   "XDG_CONFIG_HOME": str(home / "config"),
                   "XDG_DATA_HOME": str(home / "data"), "XDG_STATE_HOME": str(home / "state"),
                   "XDG_CACHE_HOME": str(home / "cache")}
            policy = {"file": "app.py", "verify": [sys.executable, "-c", "import app; assert app.value == 2"],
                      "synthetic_cloud_ok": True}
            if multi:
                policy["files"] = ["app.py", "other.py"]
                policy["verify"] = [policy["verify"],
                                    [sys.executable, "-c", "import other; assert other.value == 4"]]
            if entry.startswith("ship") or via_gateway:
                policy["shipping"] = {"repository": "fixture/demo", "base": "main",
                                      "checks": {"CI": "github-actions", "AI review": "github-actions"},
                                      "review_check": "AI review", "record_review": True,
                                      "owner_acceptance": False}
            hosted = FixtureGitHub(remote, home)
            override = (patch("forge.shipping.GitHub", return_value=hosted) if provider.confirm_ship
                        else nullcontext())
            with override, Forge(state, {"projects": {str(repo): policy}}, client, routes) as forge:
                thread = threading.Thread(target=forge.serve_forever)
                thread.start()
                with (home / "opencode.log").open("wb") as log:
                    native = subprocess.Popen(["opencode", "serve", "--hostname", "127.0.0.1",
                                               "--port", str(port)], cwd=repo, env=env,
                                              stdout=log, stderr=subprocess.STDOUT)
                    try:
                        for attempt in range(30):
                            try:
                                client.request("/api/session")
                                break
                            except Blocked:
                                if native.poll() is not None or attempt == 29:
                                    raise
                                time.sleep(0.2)
                        if entry == "command":
                            parent = client.request("/api/session", {
                                "title": "Forge smoke", "agent": "Cartman", "model": routes["Cartman"],
                                "location": {"directory": str(repo)},
                            })["data"]["id"]
                            client.request(f"/api/session/{parent}/command", {"name": "forge", "text": "Set value to 2"})
                        elif via_gateway:
                            frontend = OpenCode(f"http://127.0.0.1:{gateway.server_port}", password)
                            parent = frontend.request("/api/session", {
                                "location": {"directory": str(repo)},
                            })["data"]["id"]
                            endpoint = f"/api/session/{parent}/prompt"
                            plain = {"id": "msg_gateway_pilot", "text": "Set value to 2"}
                            try:
                                unauthenticated = OpenCode(f"http://127.0.0.1:{gateway.server_port}", "wrong")
                                unauthenticated.request(endpoint, plain)
                            except Blocked as error:
                                assert "401" in str(error)
                            else:
                                raise AssertionError("The gateway admitted an unauthenticated prompt.")
                            first = frontend.request(endpoint, plain)
                            second = frontend.request(endpoint, plain)
                            assert first["data"]["id"] == second["data"]["id"] == plain["id"]
                            try:
                                frontend.request(endpoint, {**plain, "text": "Set value to 3"})
                            except Blocked as error:
                                assert "409" in str(error)
                            else:
                                raise AssertionError("A changed prompt reused an admitted message ID.")
                            try:
                                frontend.request(f"/api/session/{parent}/command",
                                                 {"name": "review", "text": ""})
                            except Blocked as error:
                                assert "409" in str(error)
                            else:
                                raise AssertionError("A native command could launch an untracked turn.")
                        else:
                            completed = subprocess.run(
                                [sys.executable, "-m", "forge", "--state", str(state), "run",
                                 "--repo", str(repo), "--goal", "Set value to 2"],
                                check=True, capture_output=True, text=True,
                            )
                            admitted = json.loads(completed.stdout)
                            parent = admitted["session"]
                            if entry == "cancel":
                                assert provider.entered.wait(12), "No active model request to cancel"
                                cancelled = subprocess.run(
                                    [sys.executable, "-m", "forge", "--state", str(state), "cancel",
                                     "--run-id", admitted["id"]], check=True, capture_output=True, text=True,
                                )
                                assert json.loads(cancelled.stdout)["cancellation_requested"]
                        deadline = time.monotonic() + 28
                        while time.monotonic() < deadline:
                            if forge.thread and not forge.thread.is_alive():
                                break
                            time.sleep(0.15)
                        assert forge.job, "Native /forge command never reached the service"
                        if entry == "cancel":
                            observed = send(state / "forge.sock", {"action": "status", "run_id": forge.job.id})
                            assert observed["status"] == "CANCELLED", observed
                            assert list(observed["workers"]) == ["Cartman"]
                            assert len(provider.calls) == 1
                            for _ in range(30):
                                session = client.session(observed["workers"]["Cartman"])
                                if session.get("outcome") == "interrupted":
                                    break
                                time.sleep(.1)
                            assert session.get("outcome") == "interrupted", session
                            assert (repo / "app.py").read_text() == "value = 1\n"
                            print("Native cancel: active worker interrupted, no later dispatch or edit.")
                            return
                        assert forge.job.report["status"] == "PASS", forge.job.report
                        assert [payload["model"] for payload in provider.calls] == [r.lower() for r in roles]
                        assert all(not payload.get("tools") for payload in provider.calls)
                        assert "FORGE_REPO_PLUGIN_LEAKED" not in json.dumps(provider.calls)
                        assert any("local, pre-publication candidate" in str(message["content"])
                                   for message in provider.calls[-1]["messages"]
                                   if message["role"] in ("system", "developer"))
                        for payload, fields in (
                            (provider.calls[1], {"edits" if multi else "source", "handoff"}),
                            (provider.calls[2], {"verdict", "requirement", "evidence", "handoff"}),
                        ):
                            assert payload["messages"][-1]["role"] == "user", payload["messages"][-1]
                            assert not payload.get("tool_choice"), payload.get("tool_choice")
                            fmt = payload["response_format"]
                            assert fmt["type"] == "json_schema" and fmt["json_schema"]["strict"] is True
                            assert set(fmt["json_schema"]["schema"]["required"]) == fields
                        candidate = forge.job.report["candidate"]
                        for payload in provider.calls[2:]:
                            packet = next(message["content"] for message in payload["messages"]
                                          if message["role"] == "user")
                            assert candidate in packet
                            assert ("only app.py, other.py modified" if multi else "only app.py modified") in packet
                            assert "Exit: 0" in packet and "+value = 2" in packet
                            assert ("Ordered verifier receipts: " + json.dumps(forge.job.report["checks"])) in packet
                        if via_gateway:
                            for _ in range(40):
                                if frontend.session(parent).get("outcome") == "succeeded":
                                    break
                                time.sleep(.2)
                            info = frontend.session(parent)
                            assert info.get("outcome") == "succeeded", info
                            assert info["agent"] == "ForgeStatus" and info["model"]["providerID"] == "forge-status"
                            assert forge.job.report["message_id"] == "msg_gateway_pilot"
                            messages = frontend.request(f"/api/session/{parent}/message")["data"]
                            user = [message for message in messages if message["type"] == "user"]
                            assert len(user) == 1, user
                            assert "Set value to 2" in json.dumps(user)
                            responses = [message for message in messages if message["type"] == "assistant"]
                            assert len(responses) == 1, responses
                            text = "".join(part["text"] for part in responses[0]["content"] if part["type"] == "text")
                            for expected in ("Cartman is planning", "Butters is implementing", "Verification passed",
                                             "Kyle is checking", "Stan is reviewing", "**Passed**", "app.py"):
                                assert expected in text, text
                        else:
                            assert client.session(parent).get("outcome") is None
                        assert not (repo / ".opencode").exists()
                        assert (repo / "app.py").read_text() == "value = 2\n"
                        observed = send(state / "forge.sock", {"action": "status", "run_id": forge.job.id})
                        assert observed["status"] == "PASS" and len(observed["checks"]) == (2 if multi else 1)
                        if multi:
                            assert (repo / "other.py").read_text() == "value = 4\n"
                        if entry.startswith("ship") or via_gateway:
                            command_client = frontend if via_gateway else client
                            command_client.request(f"/api/session/{parent}/command", {"name": "ship", "text": ""})
                            for _ in range(30):
                                forms = client.request(f"/api/session/{parent}/form")["data"]
                                if forms:
                                    break
                                time.sleep(.2)
                            assert len(forms) == 1, forms
                            form = forms[0]
                            assert form["title"] == "Confirm Forge shipment", form
                            assert form["metadata"]["kind"] == "question"
                            assert "+value = 2" in form["fields"][0]["description"]
                            assert not (forge.job.state / "shipment.json").exists()
                            if entry == "gateway-stop":
                                frontend.request(f"/api/session/{parent}/interrupt", {"resume": False})
                            elif entry == "gateway-controls":
                                endpoint = f"/api/session/{parent}/command"
                                frontend.request(endpoint, {"name": "ship", "text": "status"})
                                frontend.request(endpoint, {"name": "ship", "text": "cancel"})
                            else:
                                approval = "ship" if provider.confirm_ship else "cancel"
                                client.request(f"/api/session/{parent}/form/{form['id']}/reply",
                                               {"answer": {"approval": approval}})
                            forge.ship_thread.join(timeout=22)
                            assert not forge.ship_thread.is_alive()
                            if provider.confirm_ship:
                                shipment = json.loads((forge.job.state / "shipment.json").read_text())
                                assert shipment["status"] == "PASS", shipment
                                assert hosted.merge_calls == [shipment["final_review"]["head"]]
                                print("Native /ship confirmation: fresh exact-head review and disposable squash merge passed.")
                            else:
                                assert not (forge.job.state / "shipment.json").exists()
                                assert subprocess.check_output(["git", "-C", str(repo), "diff", "--cached"]) == b""
                                print("Native /ship cancellation left the index unchanged.")
                            if entry == "gateway-stop":
                                assert client.request(f"/api/session/{parent}/form")["data"] == []
                                assert not (forge.job.state / "shipment.json").exists()
                            elif via_gateway:
                                expected = "Forge /ship: Shipped." if confirms else "Forge /ship: Cancelled."
                                for _ in range(50):
                                    transcript = frontend.request(f"/api/session/{parent}/message")["data"]
                                    if expected in json.dumps(transcript):
                                        break
                                    time.sleep(.2)
                                assert expected in json.dumps(transcript), transcript
                                users = [row for row in transcript if row["type"] == "user"]
                                assert len(users) == 2 and any(row.get("text") == "/ship" for row in users), users
                                if confirms:
                                    assert shipment["merged_commit"] in json.dumps(transcript)
                        print(f"Native {entry}: four routed sessions, {len(observed['checks'])} checks, PASS.")
                    except Exception:
                        # The server writes its password to stdout on startup.
                        print((home / "opencode.log").read_text().replace(password, "<redacted>"), file=sys.stderr)
                        if forge.job:
                            for role, session in forge.job.report["workers"].items():
                                messages = client.request(f"/api/session/{session}/message")
                                print(role, messages, file=sys.stderr)
                        raise
                    finally:
                        if forge.job:
                            forge.job.stop.set()
                        forge.shutdown()
                        thread.join()
                        if via_gateway and "gateway" in locals():
                            gateway.shutdown()
                            gateway.server_close()
                            gateway_thread.join()
                        native.terminate()
                        native.wait(timeout=5)
                        provider.release.set()
                        provider.shutdown()


if __name__ == "__main__":
    main("command")
    main("codex")
    main("cancel")
    main("ship")
    main("ship-confirm")
    main("gateway")
    main("gateway-confirm")
    main("gateway-stop")
    main("gateway-controls")
