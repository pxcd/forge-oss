import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

from forge.opencode import Blocked
from forge.workflow import Job, candidate_diff, dependency_fingerprint, reviewable_diff, snapshot, verification_snapshot


class ScriptedOpenCode:
    def __init__(self):
        self.roles = []
        self.interrupts = []
        self.on_answer = lambda role: None
        self.output = {
            "Cartman": {"plan": "Set value to 2"},
            "Butters": {"source": "value = 2\n"},
            "Kyle": {"verdict": "PASS", "requirement": "R1", "evidence": "value is 2"},
            "Stan": {"verdict": "PASS", "requirement": "R1", "evidence": "diff sets value to 2"},
        }

    def preflight(self, root, routes, check):
        pass

    def create_worker(self, job, role, model):
        self.roles.append(role)
        return role

    def prompt(self, session, text):
        pass

    def answer(self, session, role, model, check, timeout):
        self.on_answer(role)
        check()
        return json.dumps({"handoff": f"[{role}] Fixture handoff.", **self.output[role]})

    def interrupt(self, session):
        self.interrupts.append(session)

    def note(self, session, text):
        pass


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name).resolve()
        self.repo = base / "repo"
        self.repo.mkdir()
        self.state = base / "state"
        self.state.mkdir()
        self.target = self.repo / "app.py"
        self.target.write_text("value = 1\n")
        for argv in (["init", "-q"], ["add", "app.py"],
                     ["-c", "user.email=test@example.invalid", "-c", "user.name=Fixture", "commit", "-qm", "base"]):
            subprocess.run(["git", "-C", str(self.repo), *argv], check=True)
        self.client = ScriptedOpenCode()

    def job(self, code="import app; assert app.value == 2"):
        policy = {"file": "app.py", "verify": [sys.executable, "-c", code], "synthetic_cloud_ok": True}
        return Job(self.state, self.repo, "ses_test", "Set value to 2", policy, self.client)

    def test_pass_and_single_gate(self):
        job = self.job()
        job.run()
        self.assertEqual(job.report["status"], "PASS", job.report)
        self.assertEqual(self.client.roles, ["Cartman", "Butters", "Kyle", "Stan"])
        self.assertEqual(len(job.report["checks"]), 1)
        self.assertEqual(job.report["candidate"], job.report["checks"][0]["snapshot"])
        with self.assertRaises(Blocked):
            job.gate(job.report["candidate"])

    def test_exit_failure_even_with_pass_text(self):
        job = self.job("print('PASS'); raise SystemExit(3)")
        job.run()
        self.assertEqual(job.report["status"], "FAIL", job.report)
        self.assertEqual(job.report["checks"][0]["exit"], 3)
        self.assertEqual(self.client.roles, ["Cartman", "Butters"])

    def test_invalid_fail_is_blocked(self):
        self.client.output["Kyle"] = {"verdict": "FAIL", "requirement": "Invented", "evidence": "missing"}
        job = self.job()
        job.run()
        self.assertEqual(job.report["status"], "BLOCKED", job.report)
        self.assertNotIn("Stan", self.client.roles)

    def test_edit_after_gate_invalidates_qa(self):
        self.client.on_answer = lambda role: self.target.write_text("value = 3\n") if role == "Kyle" else None
        job = self.job()
        job.run()
        self.assertEqual(job.report["status"], "BLOCKED", job.report)
        self.assertIn("checkout changed", job.report["detail"])
        self.assertNotIn("Stan", self.client.roles)
        self.assertEqual(len(job.report["checks"]), 1)
        self.assertEqual(self.target.read_text(), "value = 3\n")

    def test_cancel_active_worker(self):
        job = self.job()
        running = threading.Event()

        def during_answer(role):
            running.set()
            job.stop.wait(5)

        self.client.on_answer = during_answer
        thread = threading.Thread(target=job.run)
        thread.start()
        self.assertTrue(running.wait(3))
        job.stop.set()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(job.report["status"], "CANCELLED", job.report)
        self.assertEqual(self.client.roles, ["Cartman"])
        self.assertEqual(self.client.interrupts, ["Cartman"])
        self.assertEqual(self.target.read_text(), "value = 1\n")

    def test_long_handoff_does_not_block_valid_work(self):
        self.client.output["Butters"]["handoff"] = "One line\n" + "More words " * 30
        job = self.job()
        job.run()
        self.assertEqual(job.report["status"], "PASS", job.report)
        self.assertLessEqual(len(job.report["handoffs"]["Butters"]), 160)
        self.assertNotIn("\n", job.report["handoffs"]["Butters"])

    def test_frozen_verification_uses_explicit_ignored_dependencies(self):
        (self.repo / ".gitignore").write_text("deps/\n")
        subprocess.run(["git", "-C", str(self.repo), "add", ".gitignore"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.email=test@example.invalid",
                        "-c", "user.name=Fixture", "commit", "-qm", "ignore dependencies"], check=True)
        (self.repo / "deps").mkdir()
        (self.repo / "deps" / "fixture.txt").write_text("dependency")
        job = self.job("from pathlib import Path; assert Path('deps/fixture.txt').read_text() == 'dependency'")
        job.policy["dependencies"] = ["deps"]
        job.run()
        self.assertEqual(job.report["status"], "PASS", job.report)
        self.assertEqual(len(job.report["checks"]), 1)
        key = job.report["checks"][0]["snapshot"]
        (self.repo / "deps" / "fixture.txt").write_text("changed after QA")
        self.assertNotEqual(verification_snapshot(self.repo, job.policy), key)
        with self.assertRaisesRegex(Blocked, "prior QA evidence"):
            job.unchanged(key)

    def test_empty_dependency_directory_mode_and_existence_are_bound(self):
        dependency = self.repo / "deps"
        dependency.mkdir(mode=0o755)
        initial = dependency_fingerprint(dependency)
        dependency.chmod(0o700)
        self.assertNotEqual(dependency_fingerprint(dependency), initial)
        dependency.rmdir()
        with self.assertRaisesRegex(Blocked, "missing or was replaced"):
            dependency_fingerprint(dependency)

    def test_multi_file_proposal_rejects_out_of_scope_path_before_any_write(self):
        job = self.job()
        job.policy["files"] = ["app.py"]
        self.client.output["Butters"] = {"edits": [
            {"path": "app.py", "source": "value = 2\n"},
            {"path": "../other.py", "source": "out of scope\n"},
        ]}
        job.run()
        self.assertEqual(job.report["status"], "BLOCKED", job.report)
        self.assertEqual(self.target.read_text(), "value = 1\n")
        self.assertEqual(job.report["checks"], [])

    def test_a_later_check_cannot_restore_mutated_inputs(self):
        job = self.job()
        job.policy["verify"] = [
            [sys.executable, "-c", "from pathlib import Path; Path('app.py').write_text('value = 3')"],
            [sys.executable, "-c", "from pathlib import Path; Path('app.py').write_text('value = 2')"],
        ]
        job.run()
        self.assertEqual(job.report["status"], "BLOCKED", job.report)
        self.assertIn("changed frozen source: app.py", job.report["detail"])
        self.assertEqual(job.report["checks"], [])
        self.assertNotIn("value = 2')", (job.state / "gate.log").read_text())
        self.assertEqual(self.client.roles, ["Cartman", "Butters"])

    def test_local_review_represents_raw_line_endings(self):
        patch = candidate_diff({"app.py": b"value = 1\n"}, {"app.py": b"value = 2\r\n"})
        self.assertIn("-value = 1\n", patch)
        self.assertIn("+value = 2\\r\n", patch)

    def test_review_includes_text_marked_binary_by_git(self):
        (self.repo / ".gitattributes").write_text("app.py -diff\n")
        self.target.write_text("value = 2\n")
        patch = reviewable_diff(self.repo, "HEAD", "--", "app.py")
        self.assertIn(b"+value = 2", patch)
        self.target.write_bytes(b"value = 2\0")
        with self.assertRaisesRegex(Blocked, "control bytes"):
            reviewable_diff(self.repo, "HEAD", "--", "app.py")

    def test_assume_unchanged_cannot_hide_verifier_inputs(self):
        subprocess.run(["git", "-C", str(self.repo), "update-index", "--assume-unchanged", "app.py"], check=True)
        self.target.write_text("value = 3\n")
        job = self.job()
        job.run()
        self.assertEqual(job.report["status"], "BLOCKED", job.report)
        self.assertIn("assume-unchanged", job.report["detail"])
        self.assertFalse(self.client.roles)

    def test_frozen_source_uses_portable_git_modes(self):
        export = self.state / "copy"
        initial = snapshot(self.repo)
        self.target.chmod(0o600)
        self.assertEqual(snapshot(self.repo, export), initial)
        self.assertEqual((export / "app.py").stat().st_mode & 0o777, 0o644)
        self.target.chmod(0o700)
        self.assertNotEqual(snapshot(self.repo, export), initial)
        self.assertEqual((export / "app.py").stat().st_mode & 0o777, 0o755)

    def test_dirty_work_is_untouched(self):
        self.target.write_text("value = 17\n")
        job = self.job()
        job.run()
        self.assertEqual(job.report["status"], "BLOCKED", job.report)
        self.assertEqual(self.client.roles, [])
        self.assertEqual(self.target.read_text(), "value = 17\n")


if __name__ == "__main__":
    unittest.main()
