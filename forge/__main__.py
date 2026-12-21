"""Launch Forge or send a local command."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import signal
import socket
from socketserver import StreamRequestHandler, UnixStreamServer
import subprocess
import sys
import threading
import time

from .delivery import prepare
from .opencode import Blocked, OpenCode
from .shipping import Shipment, checked_run, confirm, preview
from .relay import MESSAGE_ID, prompt_receipt
from .workflow import Job, ROUTES, SIZE_LIMIT, cloud_approved, record


class Forge(UnixStreamServer):
    def __init__(self, directory, config, client, routes=ROUTES):
        self.directory = directory
        self.policies = config["projects"]
        self.client = client
        self.routes = routes
        self.job = None
        self.thread = None
        self.shipment = None
        self.ship_thread = None
        self.ship_wait_cancel = threading.Event()
        self.ship_wait_run = None
        super().__init__(str(directory / "forge.sock"), Handler)

    def command(self, data):
        action = data["action"]
        if action == "shutdown":
            if self.job:
                self.job.stop.set()
            self.ship_wait_cancel.set()
            if self.shipment:
                self.shipment.stop.set()
            return {"status": "STOPPING"}
        if action == "health":
            return {"status": "LISTENING"}
        if action.startswith("ship-"):
            return self.shipping(data)
        if action in {"status", "cancel"}:
            return self.inspect(data)
        if action not in {"run", "run-root", "run-prompt", "check-prompt"}:
            raise Blocked("Unknown Forge action.")
        goal = data["goal"].strip()
        if not goal or len(goal.encode()) > 4_000:
            raise Blocked("Provide a requirement up to 4,000 bytes.")
        receipt = None
        if action in {"run-prompt", "check-prompt"}:
            message_id = data["message_id"]
            if not MESSAGE_ID.fullmatch(message_id):
                raise Blocked("Invalid OpenCode message ID.")
            receipt = prompt_receipt(self.directory, data["session"], message_id)
            digest = sha256(goal.encode()).hexdigest()
            if receipt.is_file():
                previous = json.loads(receipt.read_text())
                if previous["goal_sha256"] != digest:
                    raise Blocked("This message ID already belongs to a different prompt.")
                return previous["admission"]
        self.require_idle()
        if action == "run-root":
            root = self.require_root(data["root"])
            session = self.client.create_entry(root, self.routes["Cartman"])
            session_id = session["id"]
        else:
            session_id = data["session"]
            session = self.client.session(session_id)
            root = self.require_root(session["location"]["directory"])
        if action == "check-prompt":
            return {"status": "READY"}
        self.job = Job(self.directory, root, session_id, goal, self.policies[str(root)],
                       self.client, self.routes)
        self.job.mark(**({"input": "gateway", "message_id": message_id} if receipt is not None else {}))
        admission = {"status": "QUEUED", "id": self.job.id, "root": str(root), "session": session_id}
        if receipt is not None:
            receipt.parent.mkdir(mode=0o700, exist_ok=True)
            record(receipt, {"goal_sha256": digest, "admission": admission})
        self.thread = threading.Thread(target=self.job.run)
        self.thread.start()
        return admission

    def require_idle(self):
        if any(thread and thread.is_alive() for thread in (self.thread, self.ship_thread)):
            raise Blocked("Forge already has an active job or shipment.")

    def shipping(self, data):
        action = data["action"]
        run_id = data.get("run_id")
        session = data.get("session")
        message = data.get("chat_message")
        if message is not None and (not session or not MESSAGE_ID.fullmatch(message)):
            raise Blocked("A shipping chat receipt needs a valid session and message.")
        if session:
            context = self.client.session(session)
            root = self.require_root(context["location"]["directory"])
            if not run_id:
                if self.job and self.job.session_id == session:
                    run_id = self.job.id
                else:
                    runs = sorted(self.directory.glob("*/run.json"),
                                  key=lambda file: file.stat().st_mtime, reverse=True)
                    for file in runs:
                        candidate = json.loads(file.read_text())
                        if candidate.get("session") == session and candidate.get("status") == "PASS":
                            run_id = candidate["id"]
                            break
        run = checked_run(self.directory, run_id)
        if session and (run["session"] != session or run["root"] != str(root)):
            raise Blocked("This Forge run belongs to a different Desktop session.")
        project = self.policies[str(self.require_root(run["root"]))]
        journal_path = self.directory / run_id / "shipment.json"

        if action == "ship-status":
            if self.shipment and self.shipment.journal["id"] == run_id:
                with self.shipment.lock:
                    return dict(self.shipment.journal)
            if not journal_path.exists():
                pending = self.ship_wait_run == run_id and self.ship_thread.is_alive()
                return {"status": "AWAITING_CONFIRMATION" if pending else "NOT_STARTED", "id": run_id}
            return json.loads(journal_path.read_text())
        if action == "ship-cancel":
            if self.shipment and self.shipment.journal["id"] == run_id and self.ship_thread.is_alive():
                self.shipment.stop.set()
                return {"status": "CANCELLING", "id": run_id}
            if self.ship_wait_run == run_id and self.ship_thread.is_alive():
                self.ship_wait_cancel.set()
                return {"status": "CANCELLING", "id": run_id}
            raise Blocked("No active shipment for this run.")

        self.require_idle()
        if action == "ship-preview":
            if journal_path.exists():
                raise Blocked("This run already has a shipment. Check status or resume it.")
            if not session:
                return preview(self.directory, run_id, project)
            self.shipment = None
            self.ship_wait_cancel.clear()
            self.ship_wait_run = run_id
            self.ship_thread = threading.Thread(target=self.await_ship_form, args=(run_id, project, session, message))
            self.ship_thread.start()
            return {"status": "AWAITING_CONFIRMATION", "id": run_id}

        if action == "ship-confirm":
            journal = confirm(self.directory, run_id, project, data.get("token"), session)
        elif action in {"ship-resume", "ship-accept"}:
            journal = json.loads(journal_path.read_text())
            if journal["session"] != session:
                raise Blocked("Resume the shipment from the entry point that authorized it.")
            if journal["status"] == "PASS":
                return journal
            if action == "ship-accept":
                if journal["status"] != "AWAITING_OWNER" or data.get("head") != journal.get("head"):
                    raise Blocked("Owner acceptance must name the exact head awaiting manual acceptance.")
                journal["accepted_head"] = journal["head"]
        else:
            raise Blocked("Unknown Forge shipping action.")

        self.shipment = Shipment(self.directory, journal, project, self.client, self.routes, announce=message is None)
        self.shipment.mark(status="QUEUED")
        self.ship_thread = threading.Thread(target=self.shipment.run)
        self.ship_thread.start()
        return {"status": "QUEUED", "id": run_id}

    def await_ship_form(self, run_id, project, session, message=None):
        form_id = None
        pending = True
        outcome = {"status": "CANCELLED", "detail": "Shipment confirmation expired or was stopped."}
        try:
            shown = preview(self.directory, run_id, project, session)
            if self.ship_wait_cancel.is_set():
                return
            description = (
                f"{shown['repository']}: {shown['branch']} → {shown['base']} ({shown['base_head']})\n"
                "Approve this exact patch for commit, push, PR, independent review, and squash merge "
                "after GitHub checks and any separate owner acceptance.\n\n" + shown["patch"]
            )
            form = self.client.request(f"/api/session/{session}/form", {
                "title": "Confirm Forge shipment",
                "metadata": {"kind": "question"},
                "fields": [{"key": "approval", "type": "string", "title": "Ship this diff?",
                            "description": description, "required": True,
                            "options": [{"value": "ship", "label": "Ship this patch"},
                                        {"value": "cancel", "label": "Cancel"}]}],
            })
            form_id = form["data"]["id"]
            until = time.monotonic() + 580
            while time.monotonic() < until and not self.ship_wait_cancel.is_set():
                state = self.client.request(f"/api/session/{session}/form/{form_id}")["data"]["state"]
                if state["status"] in {"answered", "cancelled"}:
                    pending = False
                    if (state["status"] == "answered" and state["answer"].get("approval") == "ship"
                            and not self.ship_wait_cancel.is_set()):
                        journal = confirm(self.directory, shown["id"], project, shown["token"], session)
                        self.shipment = Shipment(self.directory, journal, project, self.client, self.routes,
                                                 announce=message is None)
                        self.shipment.run()
                        outcome = None
                    else:
                        outcome["detail"] = "Shipment declined. The patch was kept locally."
                    return
                self.ship_wait_cancel.wait(1)
        except (Blocked, KeyError, OSError, ValueError) as error:
            outcome = {"status": "BLOCKED", "detail": str(error)}
            if message is None:
                self.client.note(session, f"[Forge /ship] BLOCKED. {error}")
        finally:
            if message is not None and outcome is not None:
                receipt = prompt_receipt(self.directory, session, message).with_suffix(".form.json")
                receipt.parent.mkdir(mode=0o700, exist_ok=True)
                record(receipt, outcome)
            if form_id and pending:
                try:
                    self.client.request(f"/api/session/{session}/form/{form_id}", method="DELETE")
                except Blocked:
                    pass
            self.ship_wait_run = None

    def require_root(self, path):
        directory = Path(path)
        root = directory.resolve(strict=True)
        if str(root) not in self.policies or directory != root:
            raise Blocked("The directory is not a configured disposable checkout.")
        actual = subprocess.check_output(["git", "-C", str(root), "rev-parse", "--show-toplevel"],
                                         text=True, stderr=subprocess.PIPE, timeout=5)
        if Path(actual.strip()).resolve() != root:
            raise Blocked("Forge requires the exact Git root.")
        if not cloud_approved(self.policies[str(root)]):
            raise Blocked("This checkout lacks explicit Forge cloud authorization.")
        return root

    def inspect(self, data):
        action = data["action"]
        run_id = data.get("run_id")
        if self.job and ((run_id and run_id == self.job.id)
                         or (not run_id and data.get("session") == self.job.session_id)):
            active = self.thread.is_alive()
            if action == "cancel" and active:
                self.job.stop.set()
            with self.job.lock:
                return {**self.job.report, "cancellation_requested": active and self.job.stop.is_set()}
        if action == "status" and isinstance(run_id, str) and len(run_id) == 32 and all(
            ch in "0123456789abcdef" for ch in run_id
        ):
            record = self.directory / run_id / "run.json"
            if record.is_file():
                result = json.loads(record.read_text())
                if result["status"] in {"QUEUED", "RUNNING"}:
                    result.update(status="BLOCKED", detail="Forge exited without a terminal receipt.")
                return result
        raise Blocked("No matching Forge run.")



class Handler(StreamRequestHandler):
    def handle(self):
        self.request.settimeout(2)
        try:
            raw = self.rfile.readline(SIZE_LIMIT + 1)
            if not raw or len(raw) > SIZE_LIMIT:
                raise Blocked("Invalid Forge request size.")
            data = json.loads(raw)
            result = self.server.command(data)
        except (Blocked, OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
            result = {"error": str(error)}
        try:
            self.wfile.write(json.dumps(result).encode() + b"\n")
        except OSError:
            pass
        if result.get("status") == "STOPPING":
            threading.Thread(target=self.server.shutdown).start()


def listen(directory, config, client, routes=ROUTES):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.resolve() != directory or directory.stat().st_mode & 0o077:
        raise Blocked("Forge state must be a private directory with no symlink ancestors.")
    address = directory / "forge.sock"
    with Forge(directory, config, client, routes) as server:
        try:
            signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
            print(f"Forge listening at {address}", flush=True)
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            if server.job:
                server.job.stop.set()
                server.thread.join()
            server.ship_wait_cancel.set()
            if server.shipment:
                server.shipment.stop.set()
            if server.ship_thread:
                server.ship_thread.join()
            address.unlink(missing_ok=True)


def send(address, data):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(380 if data.get("action") == "ship-preview" and not data.get("session") else 12)
        client.connect(str(address))
        client.sendall(json.dumps(data).encode() + b"\n")
        with client.makefile("rb") as response:
            return json.loads(response.readline(90_000))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--config", type=Path)
    parser.add_argument("action", choices=("start", "stop", "status", "run", "watch", "cancel", "prepare", "ship", "ship-status", "ship-resume", "ship-accept", "ship-cancel"))
    parser.add_argument("--repo", type=Path)
    parser.add_argument("--goal", help="Task and acceptance criteria. Omit to read from stdin.")
    parser.add_argument("--run-id")
    parser.add_argument("--base", help="Local default branch for delivery preparation.")
    parser.add_argument("--confirm", help="Token from the exact Forge shipping preview.")
    parser.add_argument("--head", help="Exact PR head for explicit owner acceptance.")
    options = parser.parse_args()
    directory = options.state.absolute()
    try:
        if options.action == "prepare":
            print(json.dumps(prepare(directory, options.run_id, options.base), indent=2))
        elif options.action == "start":
            if not options.config:
                parser.error("--config is required to start Forge")
            os.umask(0o077)
            config = json.loads(options.config.read_text())
            client = OpenCode(config["opencode"], os.environ.get("FORGE_OPENCODE_PASSWORD"))
            listen(directory, config, client)
        else:
            address = directory / "forge.sock"
            action = options.action
            if action == "run":
                if not options.repo or not options.repo.is_absolute():
                    parser.error("run requires --repo with the absolute Git root")
                goal = options.goal if options.goal is not None else sys.stdin.read(4_001)
                data = {"action": "run-root", "root": str(options.repo), "goal": goal}
            elif action.startswith("ship"):
                if not options.run_id:
                    parser.error(f"{action} requires --run-id")
                request = "ship-confirm" if options.confirm else "ship-preview"
                data = {"action": request if action == "ship" else action, "run_id": options.run_id,
                        "token": options.confirm, "head": options.head}
            elif action in {"watch", "cancel"} or (action == "status" and options.run_id):
                if not options.run_id:
                    parser.error(f"{action} requires --run-id")
                data = {"action": "cancel" if action == "cancel" else "status", "run_id": options.run_id}
            else:
                data = {"action": "shutdown" if action == "stop" else "health"}
            previous = None
            while True:
                result = send(address, data)
                if "error" in result:
                    raise Blocked(result["error"])
                if result != previous:
                    if result.get("status") == "PREVIEW":
                        patch = result.pop("patch")
                        print(json.dumps(result, indent=2), flush=True)
                        print(patch, end="")
                    else:
                        print(json.dumps(result), flush=True)
                    previous = result
                if action != "watch" or result["status"] not in {"QUEUED", "RUNNING"}:
                    if action == "watch" and result["status"] != "PASS":
                        raise SystemExit(1)
                    break
                time.sleep(1)
    except (Blocked, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        parser.exit(1, f"forge: {error}\n")


if __name__ == "__main__":
    main()
