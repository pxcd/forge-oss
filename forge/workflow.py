from difflib import unified_diff
from hashlib import file_digest, sha256
import json
import os
import re
from pathlib import Path
import signal
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import uuid

from .opencode import Blocked


ROUTES = {
    "Cartman": {"providerID": "openai", "id": "gpt-6.2-sol", "variant": "medium"},
    "Butters": {"providerID": "lmstudio", "id": "thinkingmachines/inkling-2-mini"},
    "Kyle": {"providerID": "lmstudio", "id": "thinkingmachines/inkling-2-mini"},
    "Stan": {"providerID": "openai", "id": "gpt-6.2-sol", "variant": "medium"},
}
SIZE_LIMIT = 32_768


def git(root, *args):
    return subprocess.check_output(
        ["git", "--literal-pathspecs", "-C", str(root), *args], stderr=subprocess.PIPE, timeout=8,
    )


def reviewable_diff(root, *args):
    patch = git(root, "diff", "--text", "--no-ext-diff", "--no-textconv", "--no-color", *args)
    review_text(patch)
    return patch


def review_text(data):
    try:
        text = data.decode()
    except UnicodeDecodeError as error:
        raise Blocked("The change contains bytes that Forge cannot show in a text review.") from error
    if any(ord(c) < 32 and c not in "\t\n\r" for c in text):
        raise Blocked("The change contains control bytes that Forge cannot show in a text review.")
    return text


def candidate_diff(sources, changes):
    def lines(data):
        text = review_text(data).replace("\\", "\\\\").replace("\r", "\\r")
        return text.splitlines(keepends=True)

    output = []
    for name in sorted(changes):
        for line in unified_diff(lines(sources[name]), lines(changes[name]),
                                 fromfile=f"a/{name}", tofile=f"b/{name}"):
            output.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(output)


def path_in(root, relative):
    path = Path(relative)
    if (path.is_absolute() or not path.parts or ".." in path.parts
            or any(part.startswith(".") for part in path.parts)):
        raise Blocked("The editable file must be an ordinary repository-relative path.")
    candidate = root / path
    if candidate.resolve(strict=True) != candidate or not candidate.is_file():
        raise Blocked("The editable file must be a regular file with no symlink ancestors.")
    if candidate.stat().st_nlink != 1:
        raise Blocked("The editable file is hard-linked.")
    return candidate


def verification_policy(policy):
    return {"verify": policy.get("verify"), "dependencies": policy.get("dependencies", []),
            "tool_path": policy.get("tool_path", os.defpath)}


def cloud_approved(policy):
    return policy.get("synthetic_cloud_ok") is True or policy.get("public_cloud_ok") is True


def replace_source(target, content):
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
        replacement = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            replacement.chmod(stat.S_IMODE(target.stat().st_mode))
            replacement.replace(target)
        finally:
            replacement.unlink(missing_ok=True)


def source_snapshot(root, export=None):
    marked = git(root, "ls-files", "-v", "-z").split(b"\0")
    if any(entry and (entry[:1].islower() or entry[:1] == b"S") for entry in marked):
        raise Blocked("Forge snapshots require tracked files without assume-unchanged or skip-worktree flags.")
    digest = sha256()
    paths = git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
    for name in sorted(set(paths.split(b"\0")) - {b""}):
        path = root / os.fsdecode(name)
        if path.resolve(strict=True) != path or not path.is_file() or path.stat().st_size > 2_000_000:
            raise Blocked("Pilot snapshots require bounded regular files without symlinks.")
        contents = path.read_bytes()
        # A Git commit carries the executable bit, not the local umask or private chmod bits.
        # Verify with portable checkout permissions so the test tree matches what can be published.
        mode = 0o755 if path.stat().st_mode & 0o100 else 0o644
        digest.update(name + b"\0")
        digest.update(str(mode).encode() + b"\0")
        digest.update(sha256(contents).digest())
        if export is not None:
            copy = export / os.fsdecode(name)
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(contents)
            copy.chmod(mode)
    return digest.hexdigest()


def snapshot(root, export=None):
    digest = sha256()
    digest.update(git(root, "rev-parse", "HEAD"))
    digest.update(git(root, "ls-files", "--stage", "-z"))
    digest.update(source_snapshot(root, export).encode())
    return digest.hexdigest()


def dependency_fingerprint(directory):
    if directory.is_symlink() or not directory.is_dir():
        raise Blocked("A captured verifier dependency directory is missing or was replaced.")
    digest = sha256(str(stat.S_IMODE(directory.stat().st_mode)).encode() + b"\n")
    for path in sorted(directory.rglob("*")):
        mode = stat.S_IMODE(path.lstat().st_mode)
        if path.is_symlink():
            target = os.readlink(path)
            if Path(target).is_absolute() or not path.resolve(strict=True).is_relative_to(directory):
                raise Blocked("A verifier dependency symlink leaves its copied directory.")
            content = ["link", target]
        elif path.is_dir():
            content = ["directory"]
        elif path.is_file():
            with path.open("rb") as stream:
                content = ["file", file_digest(stream, "sha256").hexdigest()]
        else:
            raise Blocked("A verifier dependency contains an unsupported entry.")
        digest.update(json.dumps([str(path.relative_to(directory)), mode, content]).encode() + b"\n")
    return digest.hexdigest()


def dependency_snapshot(root, policy, export=None):
    dependencies = policy.get("dependencies", [])
    if not dependencies:
        return None
    digest = sha256()
    for name in dependencies:
        directory = root / name
        if (not name or directory.parent != root or directory.resolve(strict=True) != directory
                or not directory.is_dir()):
            raise Blocked("Dependencies must be existing top-level checkout directories.")
        ignored = subprocess.run(
            ["git", "-C", str(root), "check-ignore", "--quiet", "--", name],
            capture_output=True, timeout=8,
        )
        if ignored.returncode:
            raise Blocked("A configured dependency directory is not ignored by Git.")
        before = dependency_fingerprint(directory)
        if export is not None:
            copy = export / name
            shutil.copytree(directory, copy, symlinks=True)
            if dependency_fingerprint(copy) != before:
                raise Blocked("Verifier dependencies changed during capture.")
        digest.update(json.dumps([name, before]).encode() + b"\n")
    return digest.hexdigest()


def verification_snapshot(root, policy, export=None):
    key = snapshot(root, export)
    dependencies = dependency_snapshot(root, policy, export)
    return sha256((key + dependencies).encode()).hexdigest() if dependencies else key


def record(path, obj):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(obj, indent=2) + "\n")
    temporary.replace(path)


class Cancelled(Exception):
    pass


class Job:
    def __init__(self, state, root, session_id, goal, policy, client, routes=ROUTES):
        self.id = uuid.uuid4().hex
        self.state = state / self.id
        self.state.mkdir(mode=0o700)
        self.root = root
        self.session_id = session_id
        self.goal = goal
        self.policy = policy
        self.client = client
        self.routes = routes
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.report = {"id": self.id, "root": str(root), "session": session_id,
                       "status": "QUEUED", "workers": {}, "checks": [],
                       "verification_policy": verification_policy(policy)}

    def check(self):
        if self.stop.is_set():
            raise Cancelled()

    def mark(self, **updates):
        with self.lock:
            self.report.update(updates)
            record(self.state / "run.json", self.report)

    def worker(self, role, packet, fields):
        self.check()
        model = self.routes[role]
        session = self.client.create_worker(self, role, model)
        self.mark(workers={**self.report["workers"], role: session})
        try:
            self.check()
            packet += '\nAlso include a short, in-character "handoff" string on one line. Keep it separate from factual evidence.'
            self.client.prompt(session, packet)
            answer = self.client.answer(session, role, model, self.check, 180)
            self.check()
            if len(answer.encode()) > SIZE_LIMIT:
                raise Blocked(f"{role} exceeded its response budget.")
            payload = json.loads(answer)
            if not isinstance(payload, dict) or set(payload) != (set(fields) | {"handoff"}) or any(
                not isinstance(value, list if field == "edits" else str)
                for field, value in payload.items()
            ):
                raise Blocked(f"{role} did not return the required JSON fields.")
            handoff = " ".join(payload.pop("handoff").split())
            if len(handoff) > 160:
                handoff = handoff[:159].rstrip() + "…"
            if handoff:
                self.mark(handoffs={**self.report.get("handoffs", {}), role: handoff})
            return payload
        except Exception:
            try:
                self.client.interrupt(session)
            except Blocked as error:
                self.mark(interrupt_error=str(error))
                raise Blocked(f"Could not confirm interruption of {role} ({session}).") from error
            raise

    def gate(self, key):
        self.check()
        if self.report["checks"]:
            raise Blocked("The gate has already run for this assignment.")
        log = self.state / "gate.log"
        deadline = time.monotonic() + 120
        with tempfile.TemporaryDirectory(dir=self.state) as frozen, log.open("wb") as stream:
            frozen_root = Path(frozen)
            if verification_snapshot(self.root, self.policy, export=frozen_root) != key:
                raise Blocked("The checkout changed before Forge could freeze the verifier input.")
            dependencies = {name: dependency_fingerprint(frozen_root / name)
                            for name in self.policy.get("dependencies", [])}
            inputs = {path: (stat.S_IMODE(path.stat().st_mode), sha256(path.read_bytes()).digest())
                      for path in frozen_root.rglob("*") if path.is_file()
                      and path.relative_to(frozen_root).parts[0] not in dependencies}
            environment = {
                "PATH": self.policy.get("tool_path", os.defpath), "LC_ALL": "C",
                "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": str(self.state), "HOME": str(self.state),
            }
            configured = self.policy["verify"]
            commands = [configured] if configured and isinstance(configured[0], str) else configured
            if not commands or any(not argv or not all(isinstance(arg, str) for arg in argv) for argv in commands):
                raise Blocked("Configure one or more nonempty verification commands.")
            for argv in commands:
                self.check()
                stream.write((f"\nCommand: {argv!r}\n").encode())
                stream.flush()
                process = subprocess.Popen(argv, cwd=frozen, env=environment, start_new_session=True,
                                           stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT)
                try:
                    while process.poll() is None:
                        self.check()
                        if time.monotonic() >= deadline or log.stat().st_size > 512_000:
                            raise Blocked("Verification exceeded its time or output budget.")
                        time.sleep(0.08)
                finally:
                    if process.poll() is None:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait()
                # A later command may use build outputs, but every check must see the same source.
                for path, (mode, digest) in inputs.items():
                    if (path.resolve() != path or not path.is_file()
                            or stat.S_IMODE(path.stat().st_mode) != mode
                            or sha256(path.read_bytes()).digest() != digest):
                        raise Blocked(f"A verifier changed frozen source: {path.relative_to(frozen_root)}.")
                for name, before in dependencies.items():
                    if dependency_fingerprint(frozen_root / name) != before:
                        raise Blocked(f"A verifier changed frozen dependencies: {name}.")
                check = {"snapshot": key, "argv": argv, "exit": process.returncode}
                self.mark(checks=[*self.report["checks"], check])
                if process.returncode:
                    return process.returncode
        return 0

    def unchanged(self, key):
        self.check()
        if verification_snapshot(self.root, self.policy) != key:
            raise Blocked("The checkout changed. Its prior QA evidence cannot be used.")

    def verdict(self, role, packet, expected_snapshot):
        answer = self.worker(role, packet + (
            '\nReturn only JSON with string fields verdict, requirement, evidence. '
            'Use PASS, FAIL, or BLOCKED. FAIL requires requirement R1 and one concrete '
            'observation directly contradicting it. BLOCKED means incomplete evidence.'
        ), ("verdict", "requirement", "evidence"))
        self.unchanged(expected_snapshot)
        if (answer["verdict"] not in ("PASS", "FAIL", "BLOCKED") or not answer["evidence"].strip()
                or (answer["verdict"] == "FAIL" and answer["requirement"] != "R1")):
            raise Blocked(f"{role} returned an unsupported verdict.")
        self.mark(**{role.lower(): answer})
        if answer["verdict"] != "PASS":
            self.mark(status=answer["verdict"], detail=f"{role}: {answer['evidence']}")
            return False
        return True

    def show_gateway_status(self, status):
        if self.report.get("input") != "gateway":
            return
        try:
            title = self.client.session(self.session_id).get("title")
            if not title or title == "Forge task" or re.fullmatch(
                r"Forge [a-f0-9]{8} · (Running|Passed|Failed|Blocked|Cancelled)", title
            ):
                self.client.set_title(self.session_id, f"Forge {self.id[:8]} · {status}")
        except (Blocked, OSError, ValueError, KeyError):
            # A stale Desktop tab must not fail a valid run.
            pass

    def run(self):
        self.show_gateway_status("Running")
        try:
            self.workflow()
        except Cancelled:
            self.mark(status="CANCELLED", detail="Cancellation halted dispatch.")
        except (Blocked, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            self.mark(status="BLOCKED", detail=str(error))
        finally:
            titles = {"PASS": "Passed", "FAIL": "Failed", "BLOCKED": "Blocked", "CANCELLED": "Cancelled"}
            self.show_gateway_status(titles.get(self.report["status"], "Blocked"))
            if self.report.get("input") != "gateway":
                try:
                    self.client.note(self.session_id, f"[Forge {self.id[:8]}] {self.report['status']}. "
                                     f"{self.report.get('detail', '')}")
                except (Blocked, OSError, ValueError):
                    pass

    def workflow(self):
        self.check()
        if git(self.root, "status", "--porcelain", "-z"):
            raise Blocked("The pilot requires a clean disposable Git checkout.")
        if not cloud_approved(self.policy):
            raise Blocked("This checkout lacks explicit Forge cloud authorization.")
        multi = "files" in self.policy
        files = self.policy["files"] if multi else [self.policy["file"]]
        if not isinstance(files, list) or not files or len(files) > 12 or len(set(files)) != len(files):
            raise Blocked("Configure between one and twelve distinct editable files.")
        targets = {name: path_in(self.root, name) for name in files}
        git(self.root, "ls-files", "--error-unmatch", "--", *files)
        baseline = verification_snapshot(self.root, self.policy)
        self.mark(status="RUNNING", baseline=baseline)
        requirements = f"R1: {self.goal}"
        project = self.root / "AGENTS.md"
        instructions = ""
        if project.exists():
            project = path_in(self.root, "AGENTS.md")
            if project.stat().st_size > SIZE_LIMIT:
                raise Blocked("AGENTS.md exceeds the pilot's input budget.")
            instructions = "\nProject instructions:\n" + project.read_text()
        self.client.preflight(self.root, self.routes, self.check)
        plan = self.worker("Cartman", requirements + instructions + (
            f'\nPlan changes within {", ".join(files)}. Return only JSON with a short string field "plan". '
            'Keep the requirement exact.'
        ), ("plan",))
        self.unchanged(baseline)
        sources = {name: target.read_bytes() for name, target in targets.items()}
        if sum(len(content) for content in sources.values()) > SIZE_LIMIT:
            raise Blocked("The editable files exceed the combined input budget.")
        response_contract = (
            'Return an "edits" array of objects with "path" and "source" strings, one for each changed file.'
            if multi else 'Return a "source" string containing the corrected full file.'
        )
        build = self.worker("Butters", requirements + instructions + (
            f'\nCartman plan: {plan["plan"]}\nAuthorized files (JSON object keyed by path):\n'
            + json.dumps({name: content.decode() for name, content in sources.items()})
            + '\n' + response_contract
        ), ("edits",) if multi else ("source",))
        entries = build["edits"] if multi else [{"path": files[0], "source": build["source"]}]
        changes = {}
        for entry in entries:
            if (not isinstance(entry, dict) or set(entry) != {"path", "source"}
                    or not isinstance(entry["path"], str) or not isinstance(entry["source"], str)
                    or entry["path"] not in targets or entry["path"] in changes):
                raise Blocked("Butters returned duplicate, malformed, or out-of-scope edits.")
            changes[entry["path"]] = entry["source"].encode()
        changes = {name: data for name, data in changes.items() if data != sources[name]}
        if not changes:
            raise Blocked("Butters did not propose a change.")
        self.unchanged(baseline)
        applied = []
        try:
            for name, data in changes.items():
                self.check()
                target = path_in(self.root, name)
                if target.read_bytes() != sources[name]:
                    raise Blocked("An authorized file changed before Forge could edit it.")
                replace_source(target, data)
                applied.append(name)
        except (Blocked, OSError, Cancelled):
            for name in reversed(applied):
                target = path_in(self.root, name)
                if target.read_bytes() == changes[name]:
                    replace_source(target, sources[name])
            raise

        key = verification_snapshot(self.root, self.policy)
        self.mark(candidate=key)
        exit_code = self.gate(key)
        self.unchanged(key)
        if exit_code != 0:
            self.mark(status="FAIL", detail=f"Required check exited {exit_code}. See gate.log.")
            return
        changed = git(self.root, "status", "--porcelain", "-z")
        expected = {b" M " + os.fsencode(name) for name in changes}
        if set(changed.rstrip(b"\0").split(b"\0")) != expected:
            raise Blocked("The candidate contains changes outside the one authorized file.")
        diff = candidate_diff(sources, changes)
        if len(diff.encode()) > SIZE_LIMIT:
            raise Blocked("The final diff exceeds the review packet budget.")
        with (self.state / "gate.log").open("rb") as gate_log:
            gate_log.seek(max(0, os.fstat(gate_log.fileno()).st_size - 4096))
            log = gate_log.read(4096).decode(errors="replace")
        self.unchanged(key)
        packet = (
            f"{requirements}\n"
            + ("\nApply the project-specific rules below. References to a native shipping workflow apply "
               "when shipping, after this local review.\n" + instructions + "\n" if instructions else "")
            + f"Observed by Forge: the checkout started clean, and Git status after the gate shows "
            f"only {', '.join(sorted(changes))} modified. All other tracked files are unchanged from the baseline. "
            f"The diff below is the full candidate change. "
            f"Forge ran each required check once against frozen candidate {key}. "
            f"Exit: {exit_code}. Ordered verifier receipts: {json.dumps(self.report['checks'])}\n"
            f"Actual verifier output (tail):\n{log}\n"
            f"Authorized diff:\n{diff}\n"
            "Review the supplied evidence against R1. Forge owns test execution and checkout validation. "
            "Assess the evidence as recorded. Flag an observed contradiction or any genuinely missing "
            "evidence that would prevent a verdict."
        )
        if not self.verdict("Kyle", packet, key):
            return
        if not self.verdict("Stan", packet, key):
            return
        self.mark(status="PASS", paths=sorted(changes),
                  head=git(self.root, "rev-parse", "HEAD").decode().strip(),
                  branch=git(self.root, "branch", "--show-current").decode().strip(),
                  detail="Verification, Kyle QA and Stan review passed for the same snapshot.")
