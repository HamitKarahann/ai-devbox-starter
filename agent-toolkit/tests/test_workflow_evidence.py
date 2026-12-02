import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import workflow_evidence as evidence


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="feature project ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.git("init", "-q")
        self.source = self.root / "source file.txt"
        self.source.write_bytes(b"initial")
        (self.root / ".gitignore").write_text("ignored.log\n")
        self.git("add", "--", "source file.txt", ".gitignore")
        self.git("commit", "-qm", "Baseline")

    def git(self, *argv):
        return subprocess.check_output(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
             "-c", "commit.gpgsign=false", "-C", self.root, *argv]
        )

    def test_snapshot_tracks_head_index_bytes_modes_and_link_text(self):
        original = evidence.snapshot(self.root)
        index = self.root / ".git/index"
        before = index.read_bytes(), index.stat().st_mtime_ns
        self.assertEqual(original, evidence.snapshot(self.root))
        self.assertEqual(before, (index.read_bytes(), index.stat().st_mtime_ns))

        self.source.write_bytes(b"unstaged")
        unstaged = evidence.snapshot(self.root)
        self.assertNotEqual(unstaged, original)
        self.git("add", "--", "source file.txt")
        staged = evidence.snapshot(self.root)
        self.assertNotEqual(staged, unstaged)
        self.source.write_bytes(b"new working bytes")
        self.assertNotEqual(evidence.snapshot(self.root), staged)
        self.source.write_bytes(b"unstaged")
        self.assertEqual(evidence.snapshot(self.root), staged)
        self.git("commit", "-qm", "Apply stage")
        committed = evidence.snapshot(self.root)
        self.assertNotEqual(committed, staged)

        old_mode = self.source.stat().st_mode & 0o777
        self.source.chmod(old_mode | 0o100)
        self.assertNotEqual(evidence.snapshot(self.root), committed)
        self.source.chmod(old_mode)
        self.assertEqual(evidence.snapshot(self.root), committed)
        link = self.root / "link → file"
        link.symlink_to(self.source.name)
        with_link = evidence.snapshot(self.root)
        self.assertNotEqual(with_link, committed)
        link.unlink()
        link.symlink_to("./" + self.source.name)
        self.assertNotEqual(evidence.snapshot(self.root), with_link)

    def test_ignored_files_and_workflow_state_do_not_invalidate_evidence(self):
        original = evidence.snapshot(self.root)
        (self.root / "ignored.log").write_bytes(b"logs")
        state = self.root / ".devbox-workflow"
        state.mkdir()
        (state / "record.json").write_bytes(b'{"status":"done"}')
        (self.root / "empty").mkdir()
        self.assertEqual(evidence.snapshot(self.root), original)
        nested = self.root / "other/.devbox-workflow"
        nested.mkdir(parents=True)
        (nested / "real-source.txt").write_text("ordinary project input")
        self.assertNotEqual(evidence.snapshot(self.root), original)

    def test_tracks_committed_file_restored_after_staged_deletion(self):
        self.git("rm", "-q", "--", self.source.name)
        (self.root / ".gitignore").write_text("/source file.txt\n")
        deleted = evidence.snapshot(self.root)
        self.source.write_text("Restored source bytes used by the check")
        self.assertNotEqual(evidence.snapshot(self.root), deleted)

    def test_submodule_has_explicit_snapshot_error(self):
        commit = self.git("rev-parse", "HEAD").decode().strip()
        self.git("update-index", "--add", "--cacheinfo", f"160000,{commit},dependency")
        with self.assertRaisesRegex(ValueError, "submodules.*dependency"):
            evidence.snapshot(self.root)

    def test_run_check_records_failed_command_and_rejects_stale_success(self):
        check = "verification"
        failing = [sys.executable, "-c", "raise SystemExit(23)"]
        modifying = [sys.executable, "-c",
                     "from pathlib import Path; Path('source file.txt').write_text('modified')"]
        passing = [sys.executable, "-c",
                   "from pathlib import Path; assert Path('source file.txt').read_text() == 'modified'"]
        task = {"required_checks": [check], "check_commands": {check: failing}}
        with self.assertRaisesRegex(ValueError, "declared command"):
            evidence.run_check(self.root, task, check, passing)
        self.assertEqual(evidence.run_check(self.root, task, check, failing), 23)
        self.assertEqual(task["checks"][check][-1]["exit_code"], 23)
        task["check_commands"][check] = modifying
        self.assertEqual(evidence.run_check(self.root, task, check, modifying), 1)
        last = task["checks"][check][-1]
        self.assertEqual(last["exit_code"], 0)
        self.assertNotEqual(last["snapshot"], last["after_snapshot"])
        self.assertIn("checkout changed", last["error"])
        task["check_commands"][check] = passing
        self.assertEqual(evidence.run_check(self.root, task, check, passing), 0)
        self.assertEqual([item["exit_code"] for item in task["checks"][check]], [23, 0, 0])
        self.assertIsNone(task["checks"][check][-1]["error"])

    def test_run_check_records_exec_failure(self):
        check = "missing"
        task = {"required_checks": [check]}
        argv = [str(self.root / "no such command")]
        self.assertEqual(evidence.run_check(self.root, task, check, argv), 127)
        result = task["checks"][check][-1]
        self.assertEqual(result["exit_code"], 127)
        self.assertIn("No such file", result["error"])
        self.assertEqual(result["snapshot"], result["after_snapshot"])

    def test_check_cannot_validate_a_rewritten_and_restored_source_file(self):
        check = "verify"
        task = {"required_checks": [check], "criteria": {}, "owner": "Coder"}
        argv = [sys.executable, "-c",
                "from pathlib import Path; file=Path('source file.txt'); "
                "data=file.read_bytes(); file.write_text('temporary rewrite'); file.write_bytes(data)"]
        original = evidence.snapshot(self.root)
        self.assertEqual(evidence.run_check(self.root, task, check, argv, expected_snapshot=original), 1)
        self.assertEqual(evidence.snapshot(self.root), original)
        blockers = evidence.completion_blockers(task, original)
        self.assertTrue(any("did not verify" in reason and "checkout changed" in reason for reason in blockers))

    def test_checkout_override_and_parent_symlink_are_rejected(self):
        source_dir = self.root / "source"
        source_dir.mkdir()
        (source_dir / "server.py").write_text("print('hello')")
        self.git("add", "--", "source")
        with patch.dict(os.environ, {"GIT_INDEX_FILE": "/tmp/other index"}):
            with self.assertRaisesRegex(ValueError, "checkout directly"):
                evidence.snapshot(self.root)
        source_dir.rename(self.root / "other")
        source_dir.symlink_to("other", target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "parent directory"):
            evidence.snapshot(self.root)


class CompletionTests(unittest.TestCase):
    first = "sha256:" + "1" * 64
    second = "sha256:" + "2" * 64

    def setUp(self):
        self.task = {"id": "TASK-12", "owner": "Codex coder", "contributors": ["Another coder"],
                     "criteria": {"AC-01": "Fixed response"}, "required_checks": ["tests"]}

    def test_all_evidence_needs_the_final_snapshot(self):
        task, first, second = self.task, self.first, self.second
        self.assertEqual(len(evidence.completion_blockers(task, first)), 3)
        evidence.accept_criterion(task, "AC-01", "Response matched the published schema", first)
        evidence.record_review(task, "Claude reviewer", first, "approve", [])
        task["checks"] = {"tests": [{"snapshot": first, "after_snapshot": first, "error": None,
                                     "exit_code": 0, "argv": ["project test runner"]}]}
        self.assertEqual(evidence.completion_blockers(task, first), [])
        self.assertEqual(len(evidence.completion_blockers(task, second)), 3)
        task["checks"]["tests"].append({"snapshot": first, "after_snapshot": first, "error": None,
                                       "exit_code": 2, "argv": ["project test runner"]})
        self.assertEqual(evidence.completion_blockers(task, first), ["Required check 'tests' failed (exit 2)."])

    def test_approval_does_not_close_open_findings_or_allow_implementer(self):
        task, first = self.task, self.first
        finder = "Claude reviewer"
        finding = {"id": "R-001", "description": "Response ignores the requested locale"}
        for implementer in ("codex CODER", " Another Coder "):
            with self.assertRaisesRegex(ValueError, "independent reviewer"):
                evidence.record_review(task, implementer, first, "approve", [])
        evidence.record_review(task, finder, first, "changes_requested", [finding])
        evidence.record_review(task, finder, first, "approve", [])
        self.assertIn("Review finding 'R-001' is open.", evidence.completion_blockers(task, first))
        with self.assertRaisesRegex(ValueError, "independent reviewer"):
            evidence.resolve_finding(task, "R-001", "Codex coder", "Looks good", first)
        evidence.resolve_finding(task, "R-001", finder, "Verified both supported locales", first)
        self.assertNotIn("Review finding 'R-001' is open.", evidence.completion_blockers(task, first))
        evidence.record_review(task, finder, self.second, "changes_requested", [finding])
        history = task["findings"]["R-001"]["history"]
        self.assertEqual([item["status"] for item in history], ["open", "closed", "open"])
        self.assertEqual(history[1]["evidence"], "Verified both supported locales")

    def test_duplicate_and_blank_finding_ids_cannot_create_partial_review(self):
        task = self.task
        finding = {"id": "R-001", "description": "Meaningful issue"}
        for findings in ([finding, finding], [finding, {"id": "   ", "description": "Blank ID"}]):
            with self.assertRaises(ValueError):
                evidence.record_review(task, "Claude reviewer", self.first, "changes_requested", findings)
        self.assertNotIn("reviews", task)
        self.assertNotIn("findings", task)


if __name__ == "__main__":
    unittest.main()
