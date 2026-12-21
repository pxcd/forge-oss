"""Render Forge progress as a local OpenCode assistant stream, without inference."""
from hashlib import sha256
import json
import re
import time


PROVIDER = "forge-status"
MODEL = "status"
AGENT = "ForgeStatus"
SESSION_ID = re.compile(r"ses_[A-Za-z0-9]+")
MESSAGE_ID = re.compile(r"msg_[A-Za-z0-9_-]{1,100}")
TERMINAL = {"PASS": "Passed", "FAIL": "Failed", "BLOCKED": "Blocked", "CANCELLED": "Cancelled"}
PHASES = {
    "Cartman": "Cartman is planning.",
    "Butters": "Butters is implementing.",
    "Kyle": "Kyle is checking the verified change.",
    "Stan": "Stan is reviewing the candidate.",
}


def prompt_receipt(state, session, message):
    key = sha256(f"{session}\0{message}".encode()).hexdigest()
    return state / "prompts" / (key + ".json")


def event(completion, delta, finish=None):
    item = {"id": completion, "object": "chat.completion.chunk", "created": int(time.time()),
            "model": MODEL, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    return b"data: " + json.dumps(item).encode() + b"\n\n"


def shipment_updates(state, receipt, result):
    if "error" in result:
        yield f"**Forge /ship blocked.** {result['error']}\n"
        return
    run_id = result.get("id", "")
    if not re.fullmatch(r"[a-f0-9]{32}", run_id):
        yield "**Forge /ship blocked.** Invalid shipment receipt.\n"
        return
    journal = state / run_id / "shipment.json"
    form_result = receipt.with_suffix(".form.json")
    last_phase = None
    start = keepalive = time.monotonic()
    if result["status"] == "AWAITING_CONFIRMATION":
        yield "Review the patch in the confirmation before shipping.\n"
    else:
        yield "Checking Forge shipment.\n"
    while time.monotonic() - start < 32 * 60:
        if form_result.is_file():
            current = json.loads(form_result.read_text())
        elif journal.is_file():
            current = json.loads(journal.read_text())
        else:
            current = result
        status = current["status"]
        if status not in {"AWAITING_CONFIRMATION", "QUEUED", "RUNNING", "CANCELLING"}:
            title = {"PASS": "Shipped", "AWAITING_OWNER": "Awaiting owner acceptance",
                     "NOT_STARTED": "Shipment not started"}.get(status, TERMINAL.get(status, status))
            text = f"\n**Forge /ship: {title}.** {current.get('detail', '')}\n"
            if current.get("pr_url"):
                text += f"\n[GitHub pull request]({current['pr_url']})\n"
            if current.get("merged_commit"):
                text += f"\nSquash merge: `{current['merged_commit']}`.\n"
            if "remote_branch_removed" in current:
                remote = "deleted" if current["remote_branch_removed"] else "retained"
                text += f"\nRemote feature branch: {remote}.\n"
            yield text
            return
        phase = current.get("phase") or status
        if phase != last_phase:
            progress = {"RUNNING": "Preparing and publishing the verified patch.",
                        "checks": "Waiting for the required GitHub checks on the reviewed commit.",
                        "merged": "Verifying the merged revision and cleaning up the feature branch."}
            if phase in progress:
                yield f"\n- {progress[phase]}\n"
            last_phase = phase
        if time.monotonic() - keepalive >= 4:
            yield None
            keepalive = time.monotonic()
        time.sleep(0.25)
    yield "\nForge is still waiting for shipment. Use /ship status to check its journal.\n"


def stream(state, session, message):
    completion = "forge-" + message
    yield event(completion, {"role": "assistant", "content": ""})
    receipt = prompt_receipt(state, session, message)
    start = time.monotonic()
    active = None
    seen_roles = set()
    seen_checks = 0
    keepalive = start
    while time.monotonic() - start < 16 * 60:
        if active is None:
            try:
                item = json.loads(receipt.read_text())
            except FileNotFoundError:
                if time.monotonic() - start >= 12:
                    yield event(completion, {"content": "\n**Blocked.** Forge did not admit this prompt.\n"})
                    break
            else:
                if "shipment" in item:
                    for update in shipment_updates(state, receipt, item["shipment"]):
                        yield event(completion, {"content": update}) if update else b": waiting for Forge shipment\n\n"
                    break
                admission = item["admission"]
                yield event(completion, {"content": "Forge received your task.\n"})
                if (admission["session"] != session
                        or not re.fullmatch(r"[a-f0-9]{32}", admission["id"])):
                    yield event(completion, {"content": "\n**Blocked.** The Forge run could not be verified.\n"})
                    break
                active = state / admission["id"] / "run.json"
        if active is not None:
            report = json.loads(active.read_text())
            for role in ("Cartman", "Butters"):
                if role in report["workers"] and role not in seen_roles:
                    yield event(completion, {"content": f"\n- {PHASES[role]}\n"})
                    seen_roles.add(role)
            for check in report["checks"][seen_checks:]:
                result = "passed" if check["exit"] == 0 else f"failed with exit {check['exit']}"
                yield event(completion, {"content": f"\n- Verification {result}.\n"})
                seen_checks += 1
            for role in ("Kyle", "Stan"):
                if role in report["workers"] and role not in seen_roles:
                    yield event(completion, {"content": f"\n- {PHASES[role]}\n"})
                    seen_roles.add(role)
            if report["status"] in TERMINAL:
                text = f"\n**{TERMINAL[report['status']]}**\n\n{report.get('detail', '')}\n"
                if report.get("paths"):
                    paths = ", ".join(f"`{path}`" for path in report["paths"])
                    text += f"\nChanged: {paths}.\n"
                yield event(completion, {"content": text})
                break
        if time.monotonic() - keepalive >= 4:
            yield b": waiting for Forge\n\n"
            keepalive = time.monotonic()
        time.sleep(0.25)
    else:
        yield event(completion, {"content": "\nForge is still running. Use /forge status to check it.\n"})
    yield event(completion, {}, "stop")
    yield b"data: [DONE]\n\n"
