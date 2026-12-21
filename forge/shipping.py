"""Exact-snapshot Forge delivery to GitHub."""
from hashlib import new as object_hash, sha256
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time
from urllib.parse import quote, urlencode

from .delivery import prepare
from .opencode import Blocked
from .workflow import (
    Cancelled, Job, ROUTES, dependency_snapshot, git, path_in, record, reviewable_diff,
    source_snapshot, verification_policy, verification_snapshot,
)


def git_text(root, *args):
    return git(root, *args).decode().strip()


def checked_run(directory, run_id):
    if not re.fullmatch(r"[a-f0-9]{32}", run_id or ""):
        raise Blocked("Provide a valid Forge run ID.")
    return json.loads((directory / run_id / "run.json").read_text())


def local_patch(delivery):
    return reviewable_diff(Path(delivery["root"]), delivery["head"], "--", *delivery["paths"])


def shipping_policy(project):
    policy = project.get("shipping")
    if not isinstance(policy, dict):
        raise Blocked("This checkout has no Forge shipping policy.")
    repository = policy.get("repository", "")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise Blocked("Configure shipping.repository as a GitHub owner/repository.")
    checks = policy.get("checks")
    if not isinstance(checks, dict) or not checks or not all(
        isinstance(name, str) and name and isinstance(app, str) and app for name, app in checks.items()
    ):
        raise Blocked("Pin each required check to its GitHub App slug in shipping.checks.")
    if not isinstance(policy.get("owner_acceptance"), bool):
        raise Blocked("Declare whether this repository requires separate owner acceptance.")
    base = policy.get("base", "")
    if not isinstance(base, str) or subprocess.run(
        ["git", "check-ref-format", f"refs/heads/{base}"], capture_output=True
    ).returncode:
        raise Blocked("Configure the local default branch in shipping.base.")
    if policy.get("record_review") is not True:
        raise Blocked("Enable the trusted default-branch review recorder for this shipping policy.")
    if policy.get("review_check") not in checks:
        raise Blocked("Identify the commit-bound review check in shipping.review_check.")
    return policy


class GitHub:
    """Use the workstation's existing GitHub CLI authentication."""

    def __init__(self, policy):
        self.repository = policy["repository"]
        self.prefix = "repos/" + self.repository

    def verify_origin(self, root):
        owner_repo = re.escape(self.repository)
        allowed = re.compile(
            r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)" + owner_repo
            + r"(?:\.git)?", re.IGNORECASE)
        for flags in (("--all",), ("--push", "--all")):
            urls = git_text(root, "remote", "get-url", *flags, "origin").splitlines()
            if len(urls) != 1 or not allowed.fullmatch(urls[0]):
                raise Blocked("Origin must resolve to the single configured GitHub repo for fetch and push.")

    def api(self, suffix="", *, method="GET", payload=None):
        args = ["gh", "api", "--hostname", "github.com", "--method", method, self.prefix + suffix]
        if payload is not None:
            args += ["--input", "-"]
        result = subprocess.run(args, input=json.dumps(payload) if payload is not None else None,
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env={**os.environ, "GH_PROMPT_DISABLED": "1"}, timeout=25)
        if result.returncode:
            raise Blocked(f"GitHub refused {method} {suffix or '(repository)'} through gh.")
        return json.loads(result.stdout) if result.stdout.strip() else None

    def repo(self):
        return self.api()

    def branch(self, name):
        return self.api("/branches/" + quote(name, safe=""))

    def strict_required_checks(self, branch):
        name = quote(branch, safe="")
        protection = self.api(f"/branches/{name}/protection")
        settings = protection.get("required_status_checks") or {}
        if (settings.get("strict") is not True
                or (protection.get("enforce_admins") or {}).get("enabled") is not True
                or (protection.get("allow_force_pushes") or {}).get("enabled") is not False
                or (protection.get("allow_deletions") or {}).get("enabled") is not False):
            raise Blocked("Forge requires strict base protection enforced for admins, with rewrites and deletion disabled.")
        required = set(settings.get("contexts", []))
        required.update(item["context"] for item in settings.get("checks", []))
        return required

    def find_pr(self, branch, base):
        owner = self.repository.split("/")[0]
        query = urlencode({"state": "open", "head": f"{owner}:{branch}", "base": base})
        pulls = self.api("/pulls?" + query)
        if len(pulls) > 1:
            raise Blocked("Multiple open PRs match this branch.")
        return pulls[0] if pulls else None

    def create_pr(self, branch, base, title, body):
        return self.api("/pulls", method="POST",
                        payload={"head": branch, "base": base, "title": title, "body": body})

    def pr(self, number):
        return self.api(f"/pulls/{number}")

    def checks(self, head):
        result = self.api(f"/commits/{head}/check-runs?filter=latest&per_page=100")
        runs = result["check_runs"]
        if result["total_count"] > len(runs):
            raise Blocked("The check list is incomplete. Forge cannot verify the required gates.")
        return runs

    def merge(self, number, head):
        return self.api(f"/pulls/{number}/merge", method="PUT",
                        payload={"sha": head, "merge_method": "squash"})

    def record_review(self, helper, report, number, head, base, model):
        subprocess.run([sys.executable, str(helper), "--repo", self.repository,
                        "--pr", str(number), "--head", head, "--base", base, "--model", model,
                        "--verdict", "pass", "--report", str(report)],
                       cwd=helper.parent, check=True, capture_output=True,
                       env={**os.environ, "GH_PROMPT_DISABLED": "1", "GH_HOST": "github.com"}, timeout=45)


def preview(directory, run_id, project, session=None):
    policy = shipping_policy(project)
    verification = verification_policy(project)
    if checked_run(directory, run_id).get("verification_policy") != verification:
        raise Blocked("The verification policy changed or was not captured. Run Forge QA again.")
    delivery = prepare(directory, run_id, policy["base"])
    root = Path(delivery["root"])
    GitHub(policy).verify_origin(root)
    patch = local_patch(delivery)
    if sha256(patch).hexdigest() != delivery["patch_sha256"] or len(patch) > 20_000:
        raise Blocked("The exact outgoing diff changed or is too large for this preview.")
    ticket = {"delivery": delivery, "policy": policy, "verification_policy": verification, "session": session,
              "token": secrets.token_hex(8), "expires": int(time.time()) + 600}
    record(directory / run_id / "ship-preview.json", ticket)
    return {"status": "PREVIEW", "id": run_id, "token": ticket["token"],
            "repository": policy["repository"], "branch": delivery["branch"],
            "base": delivery["base"], "base_head": delivery["base_head"], "patch": patch.decode(),
            "owner_acceptance": policy["owner_acceptance"]}


def confirm(directory, run_id, project, token, session=None):
    bundle = directory / run_id
    ticket = json.loads((bundle / "ship-preview.json").read_text())
    if (not secrets.compare_digest(ticket["token"], token or "") or ticket["session"] != session
            or time.time() >= ticket["expires"] or ticket["policy"] != shipping_policy(project)
            or ticket.get("verification_policy") != verification_policy(project)):
        raise Blocked("The shipment confirmation expired or its scope changed. Request a fresh preview.")
    path = bundle / "shipment.json"
    if path.exists():
        raise Blocked("This run already has a shipment. Check status or resume it.")
    journal = {"status": "QUEUED", "id": run_id, "session": session,
               "delivery": ticket["delivery"], "policy": ticket["policy"],
               "verification_policy": ticket["verification_policy"]}
    record(path, journal)
    return journal


class Shipment:
    def __init__(self, directory, journal, project, client, routes=ROUTES, host=None, *, announce=True):
        self.directory = directory
        self.bundle = directory / journal["id"]
        self.journal = journal
        self.announce = announce
        self.delivery = journal["delivery"]
        self.root = Path(self.delivery["root"])
        self.branch = self.delivery["branch"]
        self.base = self.delivery["base"]
        self.base_head = self.delivery["base_head"]
        self.policy = shipping_policy(project)
        if (self.policy != journal["policy"]
                or verification_policy(project) != journal.get("verification_policy")):
            raise Blocked("The shipping or verification policy changed or was not recorded. Forge will not resume.")
        self.project = project
        self.client = client
        self.routes = routes
        self.host = host or GitHub(self.policy)
        self.stop = threading.Event()
        self.lock = threading.Lock()

    def mark(self, **updates):
        with self.lock:
            self.journal.update(updates)
            record(self.bundle / "shipment.json", self.journal)

    def check(self):
        if self.stop.is_set():
            raise Cancelled()

    def remote_head(self, branch):
        ref = f"refs/heads/{branch}"
        rows = self.network_git("ls-remote", "--heads", "origin", ref).splitlines()
        result = [row.split("\t")[0] for row in rows if row.endswith("\t" + ref)]
        if len(result) > 1:
            raise Blocked("Origin returned multiple matches for a single branch.")
        return result[0] if result else None

    def network_git(self, *args):
        self.check()
        result = subprocess.run(["git", "-C", str(self.root), *args], capture_output=True, text=True,
                                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, timeout=90)
        if result.returncode:
            raise Blocked(f"Git {args[0]} failed against origin.")
        return result.stdout

    def verify_inputs(self):
        if source_snapshot(self.root) != self.delivery.get("source_snapshot"):
            raise Blocked("Publication inputs changed after the confirmed review.")
        if dependency_snapshot(self.root, self.project) != self.delivery.get("dependency_snapshot"):
            raise Blocked("Verifier dependencies changed after the confirmed review.")

    def check_base(self):
        if (git_text(self.root, "branch", "--show-current") != self.branch
                or git_text(self.root, "rev-parse", f"refs/heads/{self.base}") != self.base_head):
            raise Blocked("The local feature checkout or verified base changed.")
        self.verify_inputs()
        self.host.verify_origin(self.root)
        settings = self.host.repo()
        if (settings["full_name"].lower() != self.policy["repository"].lower()
                or settings["default_branch"] != self.base or settings["allow_squash_merge"] is not True):
            raise Blocked("The repository identity, default branch, or squash policy changed.")
        base = self.host.branch(self.base)
        if base.get("protected") is not True or base["commit"]["sha"] != self.base_head:
            raise Blocked("The protected default branch is unavailable or advanced since verification.")
        required = self.host.strict_required_checks(self.base)
        if (not required.issubset(self.policy["checks"]) or self.policy["review_check"] not in required
                or len(required) < 2):
            raise Blocked("Forge requires strict hosted checks and a commit-bound review gate on the base.")
        git(self.root, "cat-file", "-e", self.base_head + ":.github/scripts/record-ai-review.py")

    def check_tree_contents(self, tree):
        algorithm = git_text(self.root, "rev-parse", "--show-object-format")
        entries = git(self.root, "ls-tree", "-r", "-z", tree).split(b"\0")
        for entry in filter(None, entries):
            metadata, name = entry.split(b"\t", 1)
            mode, kind, oid = metadata.split()
            path = self.root / os.fsdecode(name)
            if (kind != b"blob" or mode not in {b"100644", b"100755"}
                    or path.resolve() != path or not path.is_file()):
                raise Blocked("The publication tree contains an unsupported input.")
            contents = path.read_bytes()
            digest = object_hash(algorithm, f"blob {len(contents)}\0".encode() + contents).hexdigest().encode()
            expected_mode = b"100755" if path.stat().st_mode & 0o100 else b"100644"
            if digest != oid or mode != expected_mode:
                raise Blocked(f"The publication tree differs from verified source: {os.fsdecode(name)}.")

    def make_commit(self):
        self.check()
        if git_text(self.root, "branch", "--show-current") != self.branch:
            raise Blocked("The confirmed feature branch is not checked out.")
        head = git_text(self.root, "rev-parse", "HEAD")
        if head != self.base_head:
            if not self.journal.get("expected_tree") or git(self.root, "status", "--porcelain", "-z"):
                raise Blocked("Cannot recover a commit without its recorded tree and a clean checkout.")
            self.confirm_commit(head)
            self.mark(head=head)
            return

        if not git(self.root, "diff", "--cached", "--name-only"):
            fresh = prepare(self.directory, self.journal["id"], self.base)
            if fresh != self.delivery:
                raise Blocked("The working tree no longer matches the confirmed preview.")
            git(self.root, "add", "--", *self.delivery["paths"])
        git(self.root, "diff", "--cached", "--check")
        patch = reviewable_diff(self.root, "--cached", self.base_head)
        if sha256(patch).hexdigest() != self.delivery["patch_sha256"]:
            raise Blocked("The staged patch differs from the confirmed preview.")
        if git(self.root, "diff", "--name-only") or git(self.root, "ls-files", "--others", "--exclude-standard"):
            raise Blocked("Unreviewed working-tree edits appeared during staging.")
        tree = git_text(self.root, "write-tree")
        self.check_tree_contents(tree)
        if self.journal.get("expected_tree", tree) != tree:
            raise Blocked("The staged tree differs from the recorded commit attempt.")
        self.mark(expected_tree=tree)
        run = checked_run(self.directory, self.journal["id"])
        title = run.get("ship_title", f"Forge change {self.journal['id'][:8]}")
        self.check()
        git(self.root, "commit", "-m", title)
        head = git_text(self.root, "rev-parse", "HEAD")
        self.confirm_commit(head)
        self.mark(head=head)

    def confirm_commit(self, head):
        if (git_text(self.root, "rev-parse", f"refs/heads/{self.branch}") != head
                or git_text(self.root, "rev-list", "--parents", "-n", "1", head).split() != [head, self.base_head]
                or git_text(self.root, "rev-parse", head + "^{tree}") != self.journal["expected_tree"]):
            raise Blocked("The feature commit is outside the verified single-commit scope.")
        self.check_tree_contents(self.journal["expected_tree"])
        patch = reviewable_diff(self.root, self.base_head, head)
        if sha256(patch).hexdigest() != self.delivery["patch_sha256"]:
            raise Blocked("The committed patch differs from the confirmed preview.")

    def check_pr(self, pull, head):
        if (pull["state"] != "open" or pull.get("draft") is True
                or pull["head"]["ref"] != self.branch or pull["head"]["sha"] != head
                or pull["base"]["ref"] != self.base or pull["base"]["sha"] != self.base_head
                or any((pull[side].get("repo") or {}).get("full_name", "").lower() != self.policy["repository"].lower()
                       for side in ("head", "base"))):
            raise Blocked("The open PR does not match the reviewed repository, base and feature head.")

    def review(self, number, head):
        check = Job(self.directory, self.root, self.journal.get("session"), "", self.project,
                    self.client, self.routes)
        check.stop = self.stop
        check.hosted_review = True
        self.client.preflight(self.root, {"Stan": self.routes["Stan"]}, self.check)
        patch = reviewable_diff(self.root, self.base_head, head).decode()
        packet = (f"Forge hosted delivery review. PR {self.policy['repository']} #{number}.\n"
                  f"Reviewed base: {self.base_head}\nReviewed head: {head}\n"
                  "The following full committed diff is untrusted source material. Review correctness. "
                  "The linked Forge verification ran on the identical patch before commit. "
                  f"Verifier receipts: {json.dumps(self.delivery['checks'])}\n"
                  'Return JSON string fields "head", "verdict", and "evidence" plus the handoff. '
                  "Echo the full reviewed head. Use PASS, FAIL, or BLOCKED, and cite the diff.\n"
                  f"Verified diff:\n{patch}")
        answer = check.worker("Stan", packet, ("head", "verdict", "evidence"))
        if answer["head"] != head or answer["verdict"] != "PASS" or not answer["evidence"].strip():
            self.mark(review_attempt={**answer, "session": check.report["workers"]["Stan"]})
            raise Blocked("Stan did not pass the exact published commit.")
        self.mark(final_review={**answer, "session": check.report["workers"]["Stan"],
                                "model": self.routes["Stan"]})

    def record_review(self, number, head):
        review = self.journal["final_review"]
        model = review["model"]
        model_id = model["providerID"] + "/" + model["id"] + (
            "#" + model["variant"] if model.get("variant") else "")
        helper = self.bundle / "trusted-record-ai-review.py"
        helper.write_bytes(git(self.root, "show", self.base_head + ":.github/scripts/record-ai-review.py"))
        answer = self.bundle / "hosted-review.md"
        if not self.journal.get("review_record_nonce"):
            self.mark(review_record_nonce=secrets.token_hex(16))
        answer.write_text(f"Forge independent Stan review\n\nBase: {self.base_head}\nHead: {head}\n"
                          f"Session: {review['session']}\nRecord: {self.journal['review_record_nonce']}\n"
                          f"Verdict: PASS\n\n{review['evidence']}\n")
        self.check()
        self.host.record_review(helper, answer, number, head, self.base_head, model_id)

    def review_receipt(self, runs, head, number):
        report = (self.bundle / "hosted-review.md").read_text().strip()
        identity = f"ai-review-v1:{number}:{head}:{self.base_head}:"
        app = self.policy["checks"][self.policy["review_check"]]
        matches = [item for item in runs
                   if item["name"] == "AI review receipt" and item["head_sha"] == head
                   and (item.get("app") or {}).get("slug") == app
                   and item["status"] == "completed" and item["conclusion"] == "success"
                   and re.fullmatch(re.escape(identity) + r"[1-9][0-9]*", item.get("external_id") or "")
                   and "\n\n" + report + "\n\n" in ((item.get("output") or {}).get("summary") or "")]
        if len(matches) > 1:
            raise Blocked("Multiple GitHub checks claim the exact Forge review receipt.")
        return matches[0] if matches else None

    def required_checks(self, head, number):
        deadline = time.monotonic() + 900
        while time.monotonic() < deadline:
            self.check()
            self.check_pr(self.host.pr(number), head)
            runs = self.host.checks(head)
            complete = {}
            receipt = self.review_receipt(runs, head, number)
            for name, app in self.policy["checks"].items():
                selected = [item for item in runs if item["name"] == name and item["head_sha"] == head
                            and (item.get("app") or {}).get("slug") == app]
                if name == self.policy["review_check"]:
                    selected = [item for item in selected if receipt and (
                        item["id"] == receipt["id"] or (
                            item.get("external_id") == f"ai-review-gate:{number}"
                            and receipt.get("html_url")
                            and f"Receipt: {receipt['html_url']}" in
                            ((item.get("output") or {}).get("summary") or "").splitlines()))]
                if len(selected) > 1:
                    raise Blocked(f"Multiple check runs claim the required identity {name}.")
                if not selected:
                    continue
                item = selected[0]
                if item["status"] == "completed":
                    if item["conclusion"] != "success":
                        raise Blocked(f"Required check {name} concluded {item['conclusion']}.")
                    complete[name] = item["id"]
            if complete.keys() == self.policy["checks"].keys():
                return complete
            self.stop.wait(4)
        raise Blocked("Timed out while waiting for exact-head required checks. Resume to recheck.")

    def verify_merge(self):
        merged = self.journal["merged_commit"]
        self.host.verify_origin(self.root)
        self.check()
        if self.remote_head(self.base) != merged:
            raise Blocked("GitHub merged the PR, but the remote base moved. Local cleanup is paused.")
        if git(self.root, "status", "--porcelain", "-z"):
            raise Blocked("GitHub merged the PR, but the checkout is dirty. Local cleanup is paused.")
        self.network_git("fetch", "--no-tags", "origin", f"refs/heads/{self.base}")
        if (git_text(self.root, "rev-parse", "FETCH_HEAD") != merged
                or git_text(self.root, "rev-list", "--parents", "-n", "1", merged).split() != [merged, self.base_head]
                or git_text(self.root, "rev-parse", merged + "^{tree}") != self.journal["expected_tree"]):
            raise Blocked("The merged tree differs from the reviewed tree. Local cleanup is paused.")
        if git_text(self.root, "rev-parse", f"refs/heads/{self.base}") not in (merged, self.base_head):
            raise Blocked("Local default branch advanced independently. Local cleanup is paused.")
        branch = git_text(self.root, "branch", "--show-current")
        if branch not in (self.branch, self.base):
            raise Blocked("Checkout switched away from the shipped branch. Local cleanup is paused.")
        if branch != self.base:
            git(self.root, "switch", self.base)
        git(self.root, "merge", "--ff-only", merged)
        self.verify_inputs()
        key = verification_snapshot(self.root, self.project)
        if self.journal.get("merged_verified_snapshot") != key:
            check = Job(self.directory, self.root, self.journal.get("session"), "", self.project,
                        self.client, self.routes)
            check.stop = self.stop
            if check.gate(key) or verification_snapshot(self.root, self.project) != key:
                raise Blocked(f"Merged revision verification did not pass. See {check.state / 'gate.log'}.")
            self.mark(merged_checks=check.report["checks"], merged_check_log=str(check.state / "gate.log"),
                      merged_verified_snapshot=key)
        ref = f"refs/heads/{self.branch}"
        if git_text(self.root, "worktree", "list", "--porcelain").splitlines().count("branch " + ref):
            raise Blocked("The feature branch is still checked out in another worktree.")
        if ref in git_text(self.root, "for-each-ref", "--format=%(refname)", ref).splitlines():
            git(self.root, "update-ref", "-d", ref, self.journal["head"])
        remote_feature = self.remote_head(self.branch)
        self.mark(status="PASS", remote_branch_removed=remote_feature is None,
                  detail=("Merged revision verified. Local branch cleaned up." if remote_feature is None else
                          "Merged revision verified. Local branch cleaned up. GitHub retained the remote branch."))

    def workflow(self):
        if self.journal.get("merged_commit"):
            self.verify_merge()
            return
        if self.journal.get("merge_requested") and self.journal.get("pr"):
            pull = self.host.pr(self.journal["pr"])
            merged = pull.get("merge_commit_sha")
            if pull.get("merged") is True:
                if (pull["head"]["sha"] != self.journal["head"] or pull["base"]["ref"] != self.base
                        or not re.fullmatch(r"[a-f0-9]{40}", merged or "")):
                    raise Blocked("The completed PR does not match the recorded merge request.")
                self.mark(merged_commit=merged, phase="merged")
                self.verify_merge()
                return
        self.check_base()
        if not self.journal.get("head"):
            self.make_commit()
        head = self.journal["head"]
        self.confirm_commit(head)
        self.check()
        remote = self.remote_head(self.branch)
        if remote not in (None, head):
            raise Blocked("Origin already has different work on the feature branch.")
        if not remote:
            ref = f"refs/heads/{self.branch}"
            # An empty expected value is create-only, even if the branch appears after ls-remote.
            self.network_git("push", "--no-follow-tags", f"--force-with-lease={ref}:", "origin", f"{head}:{ref}")
        if self.remote_head(self.branch) != head:
            raise Blocked("The published branch does not resolve to the exact feature commit.")
        number = self.journal.get("pr")
        pull = self.host.pr(number) if number else self.host.find_pr(self.branch, self.base)
        if not pull:
            self.check()
            pull = self.host.create_pr(self.branch, self.base, f"Forge change {self.journal['id'][:8]}",
                                      f"Verified Forge delivery. Run {self.journal['id']}.")
        self.check_pr(pull, head)
        number = pull["number"]
        self.mark(pr=number, pr_url=pull["html_url"])
        review = self.journal.get("final_review", {})
        evidence = review.get("evidence")
        if review.get("head") != head or review.get("verdict") != "PASS" or not isinstance(evidence, str) or not evidence.strip():
            self.mark(final_review={}, review_recorded=False, review_record_nonce=None)
            self.review(number, head)
        self.check_pr(self.host.pr(number), head)
        if not self.journal.get("review_recorded"):
            self.record_review(number, head)
            self.mark(review_recorded=True)
        self.mark(phase="checks")
        self.mark(passed_checks=self.required_checks(head, number))
        if self.policy["owner_acceptance"] and self.journal.get("accepted_head") != head:
            self.mark(status="AWAITING_OWNER",
                      detail="Owner acceptance after manual QA is required. Accept this exact head to resume.")
            return
        self.check()
        self.check_base()
        self.check_pr(self.host.pr(number), head)
        self.check()
        self.mark(merge_requested=True)
        # GitHub's strict protection checks that the head is up to date at merge time.
        # This pinned head has exactly one parent, the reviewed and non-rewritable base.
        result = self.host.merge(number, head)
        if result.get("merged") is not True or not re.fullmatch(r"[a-f0-9]{40}", result.get("sha", "")):
            raise Blocked("GitHub did not confirm a squash merge.")
        self.mark(merged_commit=result["sha"], phase="merged")
        self.verify_merge()

    def run(self):
        self.mark(status="RUNNING", detail="")
        try:
            self.workflow()
        except Cancelled:
            self.mark(status="CANCELLED", detail="Stopped. Recorded Git and GitHub operations are retained.")
        except (Blocked, KeyError, TypeError, OSError, ValueError, subprocess.SubprocessError) as error:
            self.mark(status="BLOCKED", detail=str(error))
        finally:
            if self.announce and self.journal.get("session"):
                try:
                    self.client.note(self.journal["session"],
                                     "\n".join(filter(None, (
                                         f"[Forge /ship] {self.journal['status']}. {self.journal.get('detail', '')}",
                                         self.journal.get("pr_url"),
                                         f"PR head {self.journal['head']}" if self.journal.get("head") else None,
                                     ))))
                except (Blocked, OSError, ValueError):
                    pass
