import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from workflow_workspace import (create_workspace, ignore_case_paths, integrate_workspace, normalize_scope,
                                overlaps, verify_integrated_workspace)


class WorkflowWorktrees(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.parent = Path(temporary.name).resolve()
        self.root = self.parent / "project with spaces"
        self.root.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Workflow Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        (self.root / "src").mkdir()
        (self.root / "src/item.txt").write_text("baseline\n")
        (self.root / ".gitignore").write_text("*.ignored\n")
        self.commit(self.root, "Initial project")

    def git(self, *args, worktree=None, check=True):
        result = subprocess.run(["git", "-C", str(worktree or self.root), *args], check=check, capture_output=True,
                                env=os.environ | {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}, text=True)
        return result.stdout.strip() if check else result

    def commit(self, folder, message, *, add=(".",)):
        self.git("add", "--", *add, worktree=folder)
        self.git("commit", "-m", message, worktree=folder)
        return self.git("rev-parse", "HEAD", worktree=folder)

    def task(self, name, *paths):
        task = {"id": name, "owner": "coder-1", "paths": normalize_scope(self.root, paths)}
        task["worktree"] = create_workspace(self.root, task, self.parent / f"worktree {name}")
        return task, Path(task["worktree"]["path"])

    def test_scope_rejects_redirected_and_reserved_paths(self):
        (self.root / "alias").symlink_to(self.parent, target_is_directory=True)
        for value in ("./", "/absolute", "../escape", "src/../alias", "src/*", ".git/config",
                      "nested/.git", ".devbox-workflow/state.json", "alias", "alias/file"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_scope(self.root, [value])
        self.assertEqual(normalize_scope(self.root, ["./src/", "src", "new name.txt"]), ["src", "new name.txt"])
        self.assertTrue(overlaps("src", "src/item.txt"))
        self.assertFalse(overlaps("src", "src-old/item.txt"))

    def test_case_aliases_follow_git_checkout_setting(self):
        self.git("config", "core.ignoreCase", "false")
        self.assertFalse(ignore_case_paths(self.root))
        self.assertFalse(overlaps("SRC", "src/item.txt", ignore_case=ignore_case_paths(self.root)))
        self.assertEqual(normalize_scope(self.root, [".DEVBOX-WORKFLOW/notes.md"]), [".DEVBOX-WORKFLOW/notes.md"])
        self.git("config", "core.ignoreCase", "true")
        self.assertTrue(ignore_case_paths(self.root))
        self.assertTrue(overlaps("SRC", "src/item.txt", ignore_case=ignore_case_paths(self.root)))
        with self.assertRaisesRegex(ValueError, "assignable project scope"):
            normalize_scope(self.root, [".DEVBOX-WORKFLOW/notes.md"])
        task, path = self.task("T-1", "SRC/ITEM.TXT")
        (path / "src/item.txt").write_text("task output\n")
        tip = self.commit(path, "A change addressed with its case alias")
        self.assertEqual(integrate_workspace(self.root, task), tip)

    def test_retry_keeps_original_base_and_does_not_take_user_paths(self):
        task, path = self.task("T-1", "src")
        self.assertEqual(self.git("rev-parse", "HEAD", worktree=path), task["worktree"]["base"])
        self.assertEqual(self.git("symbolic-ref", "-q", "HEAD", worktree=path, check=False).returncode, 1)
        (self.root / "new.txt").write_text("parent advanced")
        self.commit(self.root, "Advance integration branch")
        self.assertEqual(create_workspace(self.root, task, path), task["worktree"])
        unrecorded = {key: task[key] for key in ("id", "owner", "paths")}
        self.assertEqual(create_workspace(self.root, unrecorded, path), task["worktree"])
        replacement = self.parent / "replacement"
        with self.assertRaisesRegex(ValueError, "already owns"):
            create_workspace(self.root, task, replacement)
        self.assertFalse(replacement.exists())
        with self.assertRaisesRegex(ValueError, "occupies"):
            create_workspace(self.root, unrecorded | {"id": "T-2"}, path)
        existing = self.parent / "user directory"
        existing.mkdir()
        (existing / "data").write_text("personal data")
        with self.assertRaisesRegex(ValueError, "occupies"):
            create_workspace(self.root, unrecorded, existing)
        self.assertEqual((existing / "data").read_text(), "personal data")
        with self.assertRaisesRegex(ValueError, "outside"):
            create_workspace(self.root, task, self.root / "nested")

    def test_independent_worktrees_integrate_and_keep_untracked_files(self):
        first, first_path = self.task("T-1", "src")
        second, second_path = self.task("T-2", "other.txt")
        (first_path / "src/item.txt").write_text("first change\n")
        first_tip = self.commit(first_path, "Update item")
        (second_path / "other.txt").write_text("second change\n")
        second_tip = self.commit(second_path, "Add second file")
        (self.root / "user notes").write_text("preserve me")
        self.assertEqual(integrate_workspace(self.root, first), first_tip)
        with self.assertRaisesRegex(ValueError, "latest commits"):
            verify_integrated_workspace(self.root, second)
        second_merge = integrate_workspace(self.root, second)
        self.assertEqual(self.git("rev-list", "--parents", "-1", "HEAD").split(), [second_merge, first_tip, second_tip])
        self.assertEqual((self.root / "src/item.txt").read_text(), "first change\n")
        self.assertEqual((self.root / "other.txt").read_text(), "second change\n")
        self.assertEqual((self.root / "user notes").read_text(), "preserve me")
        self.assertTrue(second_path.is_dir())
        self.assertEqual(integrate_workspace(self.root, second), second_merge)
        for task in (first, second):
            verify_integrated_workspace(self.root, task)
        (second_path / "scratch.txt").write_text("still working")
        with self.assertRaisesRegex(ValueError, "all task changes"):
            verify_integrated_workspace(self.root, second)

    def test_rejects_git_pointer_to_another_worktree_in_the_same_repository(self):
        task, path = self.task("T-1", "src")
        _, other = self.task("T-2", "other.txt")
        (path / ".git").write_bytes((other / ".git").read_bytes())
        with self.assertRaisesRegex(ValueError, "registration does not match"):
            verify_integrated_workspace(self.root, task)
        self.assertEqual(self.git("rev-parse", "HEAD"), task["worktree"]["base"])

    def test_committed_paths_include_reverted_renames_and_symlinks(self):
        task, path = self.task("T-1", "src")
        self.git("mv", "src/item.txt", "outside.txt", worktree=path)
        self.commit(path, "Rename outside task scope")
        self.git("mv", "outside.txt", "src/item.txt", worktree=path)
        self.commit(path, "Revert rename")
        with self.assertRaisesRegex(ValueError, "outside.txt"):
            integrate_workspace(self.root, task)
        self.assertEqual(self.git("rev-parse", "HEAD"), task["worktree"]["base"])
        good, good_path = self.task("T-2", "src")
        (good_path / "src/link.txt").symlink_to("item.txt")
        (good_path / "src/item.txt").unlink()
        self.commit(good_path, "Add symlink and remove old file")
        integrate_workspace(self.root, good)
        self.assertEqual(os.readlink(self.root / "src/link.txt"), "item.txt")
        self.assertFalse((self.root / "src/item.txt").exists())

    def test_conflicts_and_dirty_integration_tree_are_preserved(self):
        task, path = self.task("T-1", "src")
        (path / "src/item.txt").write_text("task output\n")
        self.commit(path, "Conflicting task commit")
        (self.root / "src/item.txt").write_text("local draft\n")
        with self.assertRaisesRegex(ValueError, "tracked changes"):
            integrate_workspace(self.root, task)
        self.assertEqual((self.root / "src/item.txt").read_text(), "local draft\n")
        current = self.commit(self.root, "Advance integration with a conflict")
        with self.assertRaisesRegex(ValueError, "Task conflicts"):
            integrate_workspace(self.root, task)
        self.assertEqual(self.git("rev-parse", "HEAD"), current)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertFalse((self.root / ".git/MERGE_HEAD").exists())
        self.assertEqual((path / "src/item.txt").read_text(), "task output\n")

    def test_protects_ignored_collisions_and_original_branch(self):
        task, path = self.task("T-1", "save.ignored")
        (path / "save.ignored").write_text("task data")
        self.git("add", "-f", "save.ignored", worktree=path)
        self.git("commit", "-m", "Track a previously ignored filename", worktree=path)
        (self.root / "save.ignored").write_text("ignored personal data")
        with self.assertRaisesRegex(ValueError, "safe"):
            integrate_workspace(self.root, task)
        self.assertEqual((self.root / "save.ignored").read_text(), "ignored personal data")
        self.assertEqual(self.git("rev-parse", "HEAD"), task["worktree"]["base"])
        self.git("switch", "-c", "different-branch")
        with self.assertRaisesRegex(ValueError, "Return to the integration branch"):
            integrate_workspace(self.root, task)

    def test_rescoped_commits_can_be_rebased_onto_new_main(self):
        task, path = self.task("T-1", "src")
        (path / "src/item.txt").write_text("task output\n")
        self.commit(path, "Task commit")
        (self.root / "shared.txt").write_text("integration output\n")
        current = self.commit(self.root, "Advance main outside task's scope")
        self.git("rebase", current, worktree=path)
        integrated = integrate_workspace(self.root, task)
        self.assertEqual(integrated, self.git("rev-parse", "HEAD", worktree=path))
        self.assertTrue((self.root / "shared.txt").is_file())

    def test_sync_merge_keeps_pristine_changes_inherited_from_main(self):
        task, path = self.task("T-1", "src")
        (path / "src/item.txt").write_text("task change\n")
        self.commit(path, "Change task-owned file")
        (self.root / "main notes.txt").write_text("independent main change\n")
        main = self.commit(self.root, "Add unrelated file on main")
        self.git("merge", "--no-edit", main, worktree=path)
        self.assertEqual(integrate_workspace(self.root, task), self.git("rev-parse", "HEAD", worktree=path))
        self.assertEqual((self.root / "main notes.txt").read_text(), "independent main change\n")
        self.assertEqual((self.root / "src/item.txt").read_text(), "task change\n")

    def test_sync_merge_rejects_an_extra_out_of_scope_edit(self):
        task, path = self.task("T-1", "src")
        (path / "src/item.txt").write_text("task change\n")
        self.commit(path, "Change task-owned file")
        (self.root / "main notes.txt").write_text("independent main change\n")
        main = self.commit(self.root, "Add unrelated file on main")
        self.git("merge", "--no-commit", main, worktree=path)
        (path / "main notes.txt").write_text("unassigned edit in merge\n")
        self.commit(path, "Merge main with unrelated modifications")
        with self.assertRaisesRegex(ValueError, "outside its assigned scope: 'main notes.txt'"):
            integrate_workspace(self.root, task)
        self.assertEqual(self.git("rev-parse", "HEAD"), main)
        self.assertEqual((self.root / "main notes.txt").read_text(), "independent main change\n")

    def test_out_of_scope_conflict_resolution_counts_even_if_it_matches_a_parent(self):
        task, path = self.task("T-1", "src")
        self.git("branch", "other")
        (self.root / "shared.txt").write_text("main\n")
        first = self.commit(self.root, "Main adds shared file")
        self.git("switch", "other")
        (self.root / "shared.txt").write_text("competing contents\n")
        second = self.commit(self.root, "Other branch adds the same file")
        self.git("switch", "main")
        # Both parents are already part of main's history, so only the task's
        # newly authored merge commit can be responsible for the resolution.
        self.git("merge", "-s", "ours", "--no-edit", second)
        main = self.git("rev-parse", "HEAD")
        self.git("merge", "--ff-only", first, worktree=path)
        conflict = self.git("merge", "--no-edit", second, worktree=path, check=False)
        self.assertEqual(conflict.returncode, 1, conflict.stderr)
        self.git("checkout", "--ours", "--", "shared.txt", worktree=path)
        self.commit(path, "Resolve conflict to the first parent's contents")
        with self.assertRaisesRegex(ValueError, "outside its assigned scope: 'shared.txt'"):
            integrate_workspace(self.root, task)
        self.assertEqual(self.git("rev-parse", "HEAD"), main)
