import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from forge.opencode import Blocked
from forge.shipping import GitHub, Shipment, confirm, preview
from forge.workflow import git, record, snapshot, verification_policy, verification_snapshot


class FixtureGitHub:
    repository = "fixture/demo"

    def __init__(self, remote, directory):
        self.remote = remote
        self.directory = directory
        self.pull = None
        self.reviewed = False
        self.report = ""
        self.merge_calls = []
        self.ci = "success"
        self.move_head = False
        self.requirement = "CI"

    def verify_origin(self, root):
        assert Path(git(root, "remote", "get-url", "origin").decode().strip()) == self.remote

    def repo(self):
        return {"full_name": self.repository, "default_branch": "main", "allow_squash_merge": True}

    def ref(self, branch):
        return git(self.remote, "rev-parse", f"refs/heads/{branch}").decode().strip()

    def branch(self, name):
        return {"protected": True, "commit": {"sha": self.ref(name)}}

    def strict_required_checks(self, branch):
        return {"CI", "AI review"}

    def find_pr(self, branch, base):
        return self.pull

    def create_pr(self, branch, base, title, body):
        self.pull = {
            "number": 7, "html_url": "https://github.com/fixture/demo/pull/7", "state": "open",
            "head": {"ref": branch, "sha": self.ref(branch), "repo": {"full_name": self.repository}},
            "base": {"ref": base, "sha": self.ref(base), "repo": {"full_name": self.repository}},
        }
        return self.pull

    def pr(self, number):
        assert number == self.pull["number"]
        if self.move_head and self.reviewed:
            return {**self.pull, "head": {**self.pull["head"], "sha": "0" * 40}}
        return self.pull

    def checks(self, head):
        checks = [dict(id=10, name=self.requirement, head_sha=head, app={"slug": "github-actions"},
                       status="completed", conclusion=self.ci)]
        receipt_url = "https://github.com/fixture/demo/runs/21"
        checks.append(dict(id=20, name="AI review", head_sha=head, external_id="ai-review-gate:7",
                           app={"slug": "github-actions"}, status="completed", conclusion="success",
                           output={"summary": "Receipt: " + receipt_url if self.reviewed else "Waiting"}))
        checks.append(dict(id=19, name="AI review receipt", head_sha=head,
                           external_id=f"ai-review-v1:7:{head}:{self.ref('main')}:18",
                           app={"slug": "github-actions"}, status="completed", conclusion="success",
                           output={"summary": "\n\nanother independent review\n\n"}))
        if self.reviewed:
            checks.append(dict(id=21, name="AI review receipt", head_sha=head,
                               external_id=f"ai-review-v1:7:{head}:{self.ref('main')}:22", html_url=receipt_url,
                               app={"slug": "github-actions"}, status="completed", conclusion="success",
                               output={"summary": f"\n\n{self.report}\n\nRecorded."}))
        return checks

    def record_review(self, helper, report, number, head, base, model):
        assert helper.read_text() == "# default-branch fixture recorder\n"
        assert self.pr(number)["head"]["sha"] == head
        assert self.pr(number)["base"]["sha"] == base
        self.report = report.read_text().strip()
        assert head in self.report
        self.reviewed = True

    def merge(self, number, head):
        self.merge_calls.append(head)
        pull = self.pr(number)
        assert pull["head"]["sha"] == head
        checkout = self.directory / "merge"
        subprocess.run(["git", "clone", "-q", str(self.remote), str(checkout)], check=True)
        git(checkout, "merge", "--squash", head)
        git(checkout, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-m", "Reviewed squash")
        merged = git(checkout, "rev-parse", "HEAD").decode().strip()
        git(checkout, "push", "origin", "main")
        git(checkout, "push", "origin", "--delete", pull["head"]["ref"])
        pull.update(state="closed", merged=True, merge_commit_sha=merged)
        return {"merged": True, "sha": merged}


class FixtureReview:
    def preflight(self, *args):
        pass

    def create_worker(self, job, role, model):
        assert job.hosted_review and role == "Stan"
        return "ses_stan"

    def prompt(self, session, packet):
        self.head = re.search(r"Reviewed head: ([a-f0-9]{40})", packet)[1]

    def answer(self, *args):
        return json.dumps({"head": self.head, "verdict": "PASS",
                           "evidence": "The committed fixture changes 1 to 2.", "handoff": "Reviewed."})

    def interrupt(self, session):
        pass


class ShippingTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.state = self.directory / "forge"
        self.state.mkdir()
        self.repo = self.directory / "repo"
        self.repo.mkdir()
        self.remote = self.directory / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.remote)], check=True)
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "Fixture")
        git(self.repo, "config", "user.email", "fixture@example.invalid")
        helper = self.repo / ".github/scripts/record-ai-review.py"
        helper.parent.mkdir(parents=True)
        helper.write_text("# default-branch fixture recorder\n")
        self.file = self.repo / "app.py"
        self.file.write_text("value = 1\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "Base")
        git(self.repo, "remote", "add", "origin", str(self.remote))
        git(self.repo, "push", "origin", "main")
        git(self.repo, "switch", "-c", "work/change")
        self.file.write_text("value = 2\n")
        self.id = "a" * 32
        self.bundle = self.state / self.id
        self.bundle.mkdir()
        candidate = snapshot(self.repo)
        verify = [sys.executable, "-c", "import app; assert app.value == 2"]
        self.policy = {
            "file": "app.py", "verify": verify, "synthetic_cloud_ok": True,
            "shipping": {"repository": "fixture/demo", "base": "main",
                         "checks": {"CI": "github-actions", "AI review": "github-actions"},
                         "review_check": "AI review", "record_review": True, "owner_acceptance": False},
        }
        record(self.bundle / "run.json", {
            "id": self.id, "root": str(self.repo), "status": "PASS", "session": "ses_fixture",
            "candidate": candidate, "checks": [{"snapshot": candidate, "argv": verify, "exit": 0}],
            "verification_policy": verification_policy(self.policy),
            "kyle": {"verdict": "PASS"}, "stan": {"verdict": "PASS"}, "paths": ["app.py"],
            "head": git(self.repo, "rev-parse", "HEAD").decode().strip(), "branch": "work/change",
            "workers": {"Kyle": "ses_kyle", "Stan": "ses_local"},
        })
        self.host = FixtureGitHub(self.remote, self.directory)

    def prepare(self):
        with patch("forge.shipping.GitHub", return_value=self.host), patch(
            "forge.delivery.shutil.which", return_value="/usr/bin/true"
        ):
            return preview(self.state, self.id, self.policy)

    def ship(self, journal=None):
        if journal is None:
            shown = self.prepare()
            journal = confirm(self.state, self.id, self.policy, shown["token"])
        shipment = Shipment(self.state, journal, self.policy, FixtureReview(), host=self.host)
        with patch("forge.delivery.shutil.which", return_value="/usr/bin/true"):
            shipment.run()
        return shipment.journal

    def test_ship_with_reviewed_head_and_real_local_git(self):
        shown = self.prepare()
        self.assertIn("+value = 2", shown["patch"])
        self.assertIsNone(self.host.pull)
        self.assertEqual(git(self.repo, "diff", "--cached"), b"")
        journal = self.ship(confirm(self.state, self.id, self.policy, shown["token"]))
        self.assertEqual(journal["status"], "PASS", journal)
        self.assertEqual(self.host.merge_calls, [journal["final_review"]["head"]])
        self.assertTrue(journal["review_record_nonce"])
        self.assertEqual(journal["passed_checks"]["AI review"], 20)
        self.assertEqual(git(self.repo, "branch", "--show-current").strip(), b"main")
        self.assertTrue(journal["remote_branch_removed"])
        self.assertEqual(len(journal["merged_checks"]), 1)

    def test_unrelated_same_head_receipt_does_not_satisfy_review(self):
        shown = self.prepare()
        journal = confirm(self.state, self.id, self.policy, shown["token"])
        shipment = Shipment(self.state, journal, self.policy, FixtureReview(), host=self.host)
        with patch("forge.delivery.shutil.which", return_value="/usr/bin/true"):
            shipment.make_commit()
        (self.bundle / "hosted-review.md").write_text("Expected Forge review with its unique record.")
        self.assertIsNone(shipment.review_receipt(self.host.checks(journal["head"]), journal["head"], 7))

    def test_preview_rejects_wrong_token_and_changed_snapshot(self):
        shown = self.prepare()
        with self.assertRaises(Blocked):
            confirm(self.state, self.id, self.policy, "wrong")
        self.file.write_text("value = 3\n")
        journal = self.ship(confirm(self.state, self.id, self.policy, shown["token"]))
        self.assertEqual(journal["status"], "BLOCKED", journal)
        self.assertIsNone(self.host.pull)

    def test_head_change_blocks_merge(self):
        self.host.move_head = True
        journal = self.ship()
        self.assertEqual(journal["status"], "BLOCKED", journal)
        self.assertEqual(self.host.merge_calls, [])

    def test_blank_review_is_invalid_even_on_resume(self):
        def blank(reviewer, *args):
            return json.dumps({"head": reviewer.head, "verdict": "PASS", "evidence": " ", "handoff": ""})

        with patch.object(FixtureReview, "answer", blank):
            journal = self.ship()
            self.assertEqual(journal["status"], "BLOCKED", journal)
            self.assertFalse(journal.get("final_review"))
            journal["final_review"] = {"head": journal["head"], "verdict": "PASS", "evidence": " "}
            journal = self.ship(journal)
            self.assertEqual(journal["status"], "BLOCKED", journal)
            self.assertFalse(journal.get("final_review"))
            self.assertEqual(self.host.merge_calls, [])
        journal = self.ship(journal)
        self.assertEqual(journal["status"], "PASS", journal)
        self.assertEqual(len(self.host.merge_calls), 1)

    def test_resume_after_staging_before_tree_is_recorded(self):
        shown = self.prepare()
        journal = confirm(self.state, self.id, self.policy, shown["token"])
        git(self.repo, "add", "--", "app.py")
        result = self.ship(journal)
        self.assertEqual(result["status"], "PASS", result)
        self.assertEqual(len(self.host.merge_calls), 1)

    def test_resume_after_commit_before_head_is_recorded(self):
        shown = self.prepare()
        journal = confirm(self.state, self.id, self.policy, shown["token"])
        git(self.repo, "add", "--", "app.py")
        journal["expected_tree"] = git(self.repo, "write-tree").decode().strip()
        git(self.repo, "commit", "-m", "Previously confirmed change")
        head = git(self.repo, "rev-parse", "HEAD").decode().strip()
        result = self.ship(journal)
        self.assertEqual(result["status"], "PASS", result)
        self.assertEqual(result["head"], head)
        self.assertEqual(self.host.merge_calls, [head])

    def test_resume_refuses_changed_companion_bytes_even_when_git_hides_them(self):
        companion = ".github/scripts/record-ai-review.py"
        (self.repo / ".git/info/attributes").write_text(f"{companion} text eol=lf\n")
        shown = self.prepare()
        journal = confirm(self.state, self.id, self.policy, shown["token"])
        git(self.repo, "add", "--", "app.py")
        (self.repo / companion).write_bytes(b"# default-branch fixture recorder\r\n")
        self.assertEqual(git(self.repo, "diff", "--name-only"), b"")
        result = self.ship(journal)
        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertIn("Publication inputs changed", result["detail"])
        self.assertIsNone(self.host.pull)

    def test_post_merge_resume_refuses_changed_ignored_dependencies(self):
        (self.repo / ".git/info/exclude").write_text("deps/\n")
        folder = self.repo / "deps"
        folder.mkdir()
        dependency = folder / "fixture.txt"
        dependency.write_text("verified input")
        self.policy["dependencies"] = ["deps"]
        run = json.loads((self.bundle / "run.json").read_text())
        run["candidate"] = verification_snapshot(self.repo, self.policy)
        run["checks"][0]["snapshot"] = run["candidate"]
        run["verification_policy"] = verification_policy(self.policy)
        record(self.bundle / "run.json", run)
        journal = self.ship()
        self.assertEqual(journal["status"], "PASS", journal)
        dependency.write_text("changed after merge")
        journal = self.ship(journal)
        self.assertEqual(journal["status"], "BLOCKED", journal)
        self.assertIn("dependencies changed", journal["detail"])
        self.assertTrue(journal["merged_commit"])
        self.assertEqual(len(self.host.merge_calls), 1)

    def test_resume_refuses_changed_ignored_dependencies(self):
        (self.repo / ".git/info/exclude").write_text("deps/\n")
        folder = self.repo / "deps"
        folder.mkdir()
        dependency = folder / "fixture.txt"
        dependency.write_text("verified input")
        self.policy["dependencies"] = ["deps"]
        run = json.loads((self.bundle / "run.json").read_text())
        run["candidate"] = verification_snapshot(self.repo, self.policy)
        run["checks"][0]["snapshot"] = run["candidate"]
        run["verification_policy"] = verification_policy(self.policy)
        record(self.bundle / "run.json", run)
        shown = self.prepare()
        journal = confirm(self.state, self.id, self.policy, shown["token"])
        git(self.repo, "add", "--", "app.py")
        dependency.write_text("replaced input")
        result = self.ship(journal)
        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertIn("dependencies changed", result["detail"])
        self.assertIsNone(self.host.pull)

    def test_resume_refuses_staging_with_a_different_patch(self):
        shown = self.prepare()
        journal = confirm(self.state, self.id, self.policy, shown["token"])
        self.file.write_text("value = 3\n")
        git(self.repo, "add", "--", "app.py")
        result = self.ship(journal)
        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertIn("changed after the confirmed review", result["detail"])
        self.assertEqual(self.host.merge_calls, [])

    def test_confirmation_rejects_a_changed_verifier(self):
        shown = self.prepare()
        self.policy["verify"] = [sys.executable, "-c", "pass"]
        with self.assertRaisesRegex(Blocked, "scope changed"):
            confirm(self.state, self.id, self.policy, shown["token"])

    def test_resume_rejects_a_changed_verifier(self):
        shown = self.prepare()
        journal = confirm(self.state, self.id, self.policy, shown["token"])
        self.policy["dependencies"] = ["different-input"]
        with self.assertRaisesRegex(Blocked, "verification policy changed"):
            self.ship(journal)
        self.assertEqual(self.host.merge_calls, [])

    def test_reviewed_tree_must_equal_the_verifier_working_tree(self):
        shown = self.prepare()
        journal = confirm(self.state, self.id, self.policy, shown["token"])
        shipment = Shipment(self.state, journal, self.policy, FixtureReview(), host=self.host)
        git(self.repo, "add", "--", "app.py")
        tree = git(self.repo, "write-tree").decode().strip()
        git(self.repo, "update-index", "--assume-unchanged", "app.py")
        self.file.write_text("value = 3\n")
        with self.assertRaisesRegex(Blocked, "publication tree differs"):
            shipment.check_tree_contents(tree)

    def test_failing_check_blocks_merge(self):
        self.host.ci = "failure"
        journal = self.ship()
        self.assertIn("concluded failure", journal["detail"])
        self.assertEqual(self.host.merge_calls, [])

    def test_lost_merge_response_resumes_without_second_merge(self):
        original = self.host.merge

        def lost(number, head):
            original(number, head)
            raise Blocked("The merge response was lost.")

        self.host.merge = lost
        journal = self.ship()
        self.assertEqual(journal["status"], "BLOCKED", journal)
        self.assertNotIn("merged_commit", journal)
        journal = self.ship(journal)
        self.assertEqual(journal["status"], "PASS", journal)
        self.assertEqual(len(self.host.merge_calls), 1)

    def test_github_gate_requires_strict_protection_without_admin_bypass(self):
        host = GitHub(self.policy["shipping"])
        protection = {"required_status_checks": {"strict": True, "contexts": ["CI", "AI review"]},
                      "enforce_admins": {"enabled": True}, "allow_force_pushes": {"enabled": False},
                      "allow_deletions": {"enabled": False}}
        with patch.object(host, "api", return_value=protection):
            self.assertEqual(host.strict_required_checks("main"), {"CI", "AI review"})
            protection["enforce_admins"]["enabled"] = False
            with self.assertRaisesRegex(Blocked, "enforced for admins"):
                host.strict_required_checks("main")

    def test_github_merge_wire_pins_exact_reviewed_head(self):
        host = GitHub(self.policy["shipping"])
        head = "3" * 40
        with patch("forge.shipping.subprocess.run", return_value=subprocess.CompletedProcess(
            [], 0, stdout='{"merged":true}', stderr=""
        )) as run:
            self.assertTrue(host.merge(7, head)["merged"])
        args = run.call_args.args[0]
        self.assertIn("PUT", args)
        self.assertIn("repos/fixture/demo/pulls/7/merge", args)
        self.assertEqual(json.loads(run.call_args.kwargs["input"]),
                         {"sha": head, "merge_method": "squash"})

    def test_owner_resume_refuses_a_different_local_branch_before_merging(self):
        self.policy["shipping"]["owner_acceptance"] = True
        journal = self.ship()
        self.assertEqual(journal["status"], "AWAITING_OWNER", journal)
        git(self.repo, "switch", "-c", "work/other")
        journal["accepted_head"] = journal["head"]
        result = self.ship(journal)
        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertIn("local feature checkout", result["detail"])
        self.assertEqual(self.host.merge_calls, [])

    def test_separate_owner_acceptance_resumes_without_repeating_review(self):
        self.policy["shipping"]["owner_acceptance"] = True
        journal = self.ship()
        self.assertEqual(journal["status"], "AWAITING_OWNER", journal)
        self.assertEqual(self.host.merge_calls, [])
        journal["accepted_head"] = journal["head"]
        journal = self.ship(journal)
        self.assertEqual(journal["status"], "PASS", journal)
        self.assertEqual(len(self.host.merge_calls), 1)
