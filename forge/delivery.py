"""Prepare a local delivery receipt for a passing, unchanged feature snapshot."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from .opencode import Blocked
from .workflow import dependency_snapshot, git, path_in, record, reviewable_diff, source_snapshot, verification_snapshot


def prepare(directory, run_id, base):
    if not re.fullmatch(r"[0-9a-f]{32}", run_id or ""):
        raise Blocked("A valid Forge run ID is required.")
    if not base:
        raise Blocked("Provide the local default branch explicitly.")
    bundle = directory / run_id
    run = json.loads((bundle / "run.json").read_text())
    if (run["status"] != "PASS" or not run.get("paths") or not run.get("checks")
            or any(item["exit"] or item["snapshot"] != run["candidate"] for item in run["checks"])
            or any(run[role]["verdict"] != "PASS" for role in ("kyle", "stan"))):
        raise Blocked("Delivery requires passing verification and two verdicts on the same candidate.")
    root = Path(run["root"])
    base_ref = f"refs/heads/{base}"
    if subprocess.run(["git", "check-ref-format", base_ref], capture_output=True).returncode:
        raise Blocked("The requested base is not a valid local branch name.")
    branch = git(root, "branch", "--show-current").decode().strip()
    head = git(root, "rev-parse", "HEAD").decode().strip()
    base_head = git(root, "rev-parse", "--verify", base_ref).decode().strip()
    if not branch or branch == base or branch != run["branch"] or head != run["head"] or base_head != head:
        raise Blocked("Delivery requires the original feature branch based directly on the current local base.")
    verification = run.get("verification_policy", {})
    if verification_snapshot(root, verification) != run["candidate"]:
        raise Blocked("The checkout or verifier dependencies changed after review.")
    paths = run["paths"]
    contents = {name: path_in(root, name).read_bytes() for name in paths}
    changed = set(git(root, "status", "--porcelain", "-z").rstrip(b"\0").split(b"\0"))
    if changed != {b" M " + os.fsencode(name) for name in paths}:
        raise Blocked("The checkout contains changes outside the reviewed delivery scope.")
    scanner = shutil.which("gitleaks")
    if not scanner:
        raise Blocked("Gitleaks is required to prepare this delivery.")
    with (bundle / "delivery-scan.log").open("wb") as log:
        for data in contents.values():
            scan = subprocess.run([scanner, "stdin", "--redact=100", "--no-banner"],
                                  cwd=bundle, input=data, stdout=log, stderr=subprocess.STDOUT,
                                  env={"PATH": os.defpath}, timeout=30)
            if scan.returncode:
                raise Blocked("The delivery credential scan failed. Review the redacted log.")
    patch = reviewable_diff(root, head, "--", *paths)
    dependencies = dependency_snapshot(root, verification)
    verified_source = source_snapshot(root)
    if verification_snapshot(root, verification) != run["candidate"]:
        raise Blocked("The checkout or verifier dependencies changed during delivery preparation.")
    result = {"status": "READY", "id": run_id, "root": str(root), "branch": branch, "head": head,
              "base": base, "base_head": base_head, "candidate": run["candidate"], "paths": paths,
              "patch_sha256": sha256(patch).hexdigest(),
              "files_sha256": {name: sha256(data).hexdigest() for name, data in contents.items()},
              "checks": run["checks"], "review_sessions": {role: run["workers"][role] for role in ("Kyle", "Stan")},
              "credential_scan": "PASS", "dependency_snapshot": dependencies, "source_snapshot": verified_source}
    record(bundle / "delivery.json", result)
    return result
