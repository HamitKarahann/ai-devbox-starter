"""Check file ownership and integrate changes from managed Git worktrees."""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess

from storage import check_path, file_info


_GIT_OVERRIDES = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_QUARANTINE_PATH", "GIT_NAMESPACE",
)
_IN_PROGRESS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply", "rebase-merge", "sequencer", "BISECT_LOG")
_OBJECT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")


def _scope_path(value, *, ignore_case=False):
    if not isinstance(value, str) or not value.strip() or any(ch in value for ch in "\\*?[]\x00\r\n"):
        raise ValueError(f"Expected a project-relative file or directory path: {value!r}")
    path = PurePosixPath(value)
    first = path.parts[0] if path.parts else ""
    if (path.is_absolute() or not path.parts or ".." in path.parts
            or any(part.casefold() == ".git" for part in path.parts)
            or (first.casefold() if ignore_case else first) == ".devbox-workflow"):
        raise ValueError(f"Path leaves the assignable project scope: {value!r}")
    return path


def normalize_scope(root, paths):
    """Return canonical, explicit task paths without following filesystem links."""
    ignore_case = ignore_case_paths(root)
    normalized = []
    for value in paths:
        path = _scope_path(value, ignore_case=ignore_case)
        check_path(root / path)
        item = path.as_posix()
        if item not in normalized:
            normalized.append(item)
    if not normalized:
        raise ValueError("Assign at least one project file or directory to the task.")
    return normalized


def overlaps(left, right, *, ignore_case=False):
    if ignore_case:
        left, right = left.casefold(), right.casefold()
    return left == right or left.startswith(right + "/") or right.startswith(left + "/")


def _git(root, *args):
    if any(key in os.environ for key in _GIT_OVERRIDES):
        raise ValueError("Unset Git repository and index overrides before managing task worktrees.")
    # Run the system Git even if the project provides a conflicting executable.
    env = os.environ | {"PATH": os.defpath, "GIT_OPTIONAL_LOCKS": "0"}
    return subprocess.run(["git", "--no-replace-objects", "-C", str(root), *args],
                          env=env, stdin=subprocess.DEVNULL, capture_output=True)


def _checked(result, message):
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip()
        raise ValueError(f"{message}\n{detail}" if detail else message)
    return result.stdout


def _git_output(root, *args, message):
    return _checked(_git(root, *args), message)


def ignore_case_paths(root):
    """Use Git's filesystem setting for case-insensitive checkout aliases."""
    result = _git(root, "config", "--type=bool", "--get", "core.ignoreCase")
    if result.returncode == 1:
        return False
    value = _checked(result, "Cannot check Git's path case setting.")
    return value.strip() == b"true"


def _head(root):
    head = _git_output(root, "rev-parse", "--verify", "HEAD^{commit}",
                       message="Commit a project baseline before preparing a task worktree.").strip().decode()
    ref = _git(root, "symbolic-ref", "--quiet", "HEAD")
    target_ref = None if ref.returncode == 1 else os.fsdecode(_checked(ref, "Cannot read the integration branch.").rstrip(b"\n"))
    return head, target_ref


def _ancestor(root, base, head):
    result = _git(root, "merge-base", "--is-ancestor", base, head)
    if result.returncode == 1:
        return False
    _checked(result, "Cannot verify task commit ancestry.")
    return True


def _clean(root, *, include_untracked):
    admin = Path(os.fsdecode(_git_output(root, "rev-parse", "--absolute-git-dir",
                                        message="Cannot read the worktree's Git directory.").removesuffix(b"\n")))
    if any((admin / name).exists() for name in _IN_PROGRESS):
        raise ValueError(f"Finish the existing Git operation in {root} before integrating a task.")
    entries = _git_output(root, "ls-files", "-v", "-z", message=f"Cannot inspect the Git index in {root}.")
    if any(entry[:1] == b"S" or entry[:1].islower() for entry in entries.split(b"\0")):
        raise ValueError(f"Clear skip-worktree and assume-unchanged entries in {root} before integrating a task.")
    mode = "all" if include_untracked else "no"
    status = _git_output(root, "status", "--porcelain=v1", "-z", f"--untracked-files={mode}", "--ignore-submodules=none",
                         message=f"Cannot inspect worktree status in {root}.")
    if status:
        what = "all task changes" if include_untracked else "tracked changes to the integration checkout"
        raise ValueError(f"Commit or set aside {what} in {root} first.")


def _registration(root, destination):
    listed = _git_output(root, "worktree", "list", "--porcelain", "-z", message="Cannot read Git worktree registrations.")
    for record in listed.split(b"\0\0"):
        fields = record.split(b"\0")
        if fields[0] == b"worktree " + os.fsencode(destination):
            return next((line[7:].decode(errors="replace") for line in fields[1:] if line.startswith(b"locked ")), "")
    return None


def _marker(root, task, destination, target_ref):
    # Git writes this lock reason while creating the worktree. It identifies a
    # checkout we can adopt if interrupted before the ledger was published.
    data = json.dumps([str(root), task['id'], task['owner'], task['paths'], str(destination), target_ref], ensure_ascii=True)
    digest = hashlib.sha256(data.encode()).hexdigest()
    return f"devbox-workflow:{digest}:"


def _destination(root, supplied):
    destination = Path(os.path.abspath(root / supplied))
    check_path(destination)
    if destination.is_relative_to(root) or root.is_relative_to(destination):
        raise ValueError("Choose a task worktree location outside the integration checkout.")
    if not destination.parent.is_dir():
        raise ValueError(f"Create the worktree's parent directory first: {destination.parent}")
    enclosing = _git(destination.parent, "rev-parse", "--is-inside-work-tree")
    if enclosing.returncode == 0 and enclosing.stdout.strip() == b"true":
        raise ValueError(f"Choose a task worktree location outside the other checkout at {destination.parent}.")
    return destination


def _workspace_head(root, task, record):
    path = _destination(root, record['path'])
    base = record['base']
    if not isinstance(base, str) or not _OBJECT_ID.fullmatch(base):
        raise ValueError("The task's worktree record has an invalid baseline.")
    target_ref = record['target_ref']
    if _registration(root, path) != _marker(root, task, path, target_ref) + base:
        raise ValueError(f"Expected the managed worktree for {task['id']} at {path}. Restore its Git registration before proceeding.")
    metadata = file_info(path / ".git")
    if metadata is None or not stat.S_ISREG(metadata.st_mode):
        raise ValueError(f"Cannot verify Git worktree metadata at {path}.")
    common = "Cannot verify that the task worktree belongs to the integration repository."
    source = _git_output(root, "rev-parse", "--path-format=absolute", "--git-common-dir", message=common).removesuffix(b"\n")
    linked = _git_output(path, "rev-parse", "--path-format=absolute", "--git-common-dir", message=common).removesuffix(b"\n")
    top = _git_output(path, "rev-parse", "--show-toplevel", message=common).removesuffix(b"\n")
    if source != linked or Path(os.fsdecode(top)) != path:
        raise ValueError(common)
    admin = Path(os.fsdecode(_git_output(path, "rev-parse", "--absolute-git-dir", message=common).removesuffix(b"\n")))
    backlink = admin / "gitdir"
    backlink_info = file_info(backlink)
    if backlink_info is None or not stat.S_ISREG(backlink_info.st_mode):
        raise ValueError(f"The linked Git registration does not match {path}.")
    registered_file = admin / os.fsdecode(backlink.read_bytes().removesuffix(b"\n"))
    if registered_file.resolve() != path / ".git":
        raise ValueError(f"The linked Git registration does not match {path}.")
    head, ref = _head(path)
    if ref is not None or not _ancestor(root, base, head):
        raise ValueError(f"Use the managed detached worktree based on {base} at {path}.")
    return path, head


def create_workspace(root, task, destination):
    """Create or recover a detached checkout of the integrated HEAD."""
    path = _destination(root, destination)
    if saved := task.get('worktree'):
        if Path(saved['path']) != path:
            raise ValueError(f"Task {task['id']} already owns the worktree at {saved['path']}. Reuse that checkout.")
        _workspace_head(root, task, saved)
        return saved
    base, target_ref = _head(root)
    marker = _marker(root, task, path, target_ref)
    registration = _registration(root, path)
    if registration is not None or file_info(path) is not None:
        if not registration or not registration.startswith(marker):
            raise ValueError(f"A file, directory or other worktree already occupies {path}. Choose a new path.")
        base = registration.removeprefix(marker)
    else:
        _git_output(root, "worktree", "add", "--detach", "--lock", "--reason", marker + base, "--", str(path), base,
                    message=f"Cannot create a task worktree at {path}.")
    record = {"path": str(path), "base": base, "target_ref": target_ref}
    _workspace_head(root, task, record)
    return record


def _verify_paths(root, task, changed):
    ignore_case = ignore_case_paths(root)
    scope = [_scope_path(value, ignore_case=ignore_case).parts for value in task['paths']]
    if ignore_case:
        scope = [tuple(part.casefold() for part in path) for path in scope]
    outside = []
    for value in changed.split(b"\0"):
        if not value:
            continue
        file = os.fsdecode(value)
        parts = PurePosixPath(file.casefold() if ignore_case else file).parts
        if not any(parts[:len(path)] == path for path in scope):
            outside.append(file)
    if outside:
        examples = ", ".join(repr(file) for file in sorted(set(outside))[:8])
        raise ValueError(f"Task {task['id']} changed paths outside its assigned scope: {examples}")


def _merge_preview(root, first, second):
    result = _git(root, "merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", first, second)
    if result.returncode not in (0, 1):
        _checked(result, "Cannot prepare the merge. Git must support merge-tree --write-tree.")
    tree, _, conflicts = result.stdout.partition(b"\0")
    identifier = tree.decode(errors="replace")
    if not _OBJECT_ID.fullmatch(identifier) or bool(conflicts) != (result.returncode == 1):
        raise ValueError("Git did not return a valid merge preview.")
    return identifier, conflicts


def _changed_paths(root, before, after):
    return _git_output(root, "diff-tree", "--no-commit-id", "--name-only", "--no-renames", "--no-ext-diff", "-r", "-z",
                       before, after, "--", message="Cannot inspect changed paths in the proposed Git tree.")


def _verify_task_history(root, task, current, tip):
    # A rename in an intermediate commit still counts, even if a subsequent
    # commit restored the original path. Only commits unique to the task are checked.
    span = f"{current}..{tip}"
    message = "Cannot inspect paths in the task commits."
    changed = _git_output(root, "log", "--no-merges", "--format=", "--name-only", "--no-renames", "--no-ext-diff", "-z",
                          span, "--", message=message)
    _verify_paths(root, task, changed)
    merges = _git_output(root, "rev-list", "--min-parents=2", "--parents", span, message=message)
    for row in merges.decode().splitlines():
        commit, *parents = row.split()
        if len(parents) != 2:
            raise ValueError("Use separate two-parent merges or rebase onto the integration branch before retrying.")
        # A plain first-parent diff treats inherited changes as task edits.
        # Compare with Git's merge of the original parents instead. An actual
        # conflict is task-owned work even if it takes a parent's exact contents.
        preview, conflicts = _merge_preview(root, *parents)
        _verify_paths(root, task, conflicts)
        _verify_paths(root, task, _changed_paths(root, preview, commit))


def _integration_inputs(root, task):
    record = task['worktree']
    current, ref = _head(root)
    if ref != record['target_ref'] or not _ancestor(root, record['base'], current):
        raise ValueError("Return to the integration branch and its original history before integrating this task.")
    path, tip = _workspace_head(root, task, record)
    _clean(path, include_untracked=True)
    _verify_task_history(root, task, current, tip)
    return current, ref, tip


def verify_integrated_workspace(root, task):
    """Verify that the current managed task head is clean and was integrated."""
    current, _, tip = _integration_inputs(root, task)
    if not _ancestor(root, tip, current):
        raise ValueError(f"Integrate the latest commits for task {task['id']} before recording evidence or completing it.")


def integrate_workspace(root, task):
    """Integrate clean, scoped commits while keeping Git conflicts out of the caller's tree."""
    current, ref, tip = _integration_inputs(root, task)
    if _ancestor(root, tip, current):
        return current
    _clean(root, include_untracked=False)
    tree = tip
    diverged = not _ancestor(root, current, tip)
    if diverged:
        tree, conflicts = _merge_preview(root, current, tip)
        if conflicts:
            raise ValueError("Task conflicts with the integration branch. Rebase the task worktree onto the integration HEAD and resolve conflicts there.")
    _verify_paths(root, task, _changed_paths(root, current, tree))
    commit = tree
    if diverged:
        commit = _git_output(root, "commit-tree", tree, "-p", current, "-p", tip, "-m", f"Integrate task {task['id']}",
                             message="Cannot create an integration commit. Check the repository's Git identity and signing settings.").strip().decode()
    if (current, ref, tip) != _integration_inputs(root, task):
        raise ValueError("Task or integration HEAD changed while preparing the merge. Review the change and retry.")
    _clean(root, include_untracked=False)
    _git_output(root, "merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", "--no-edit", "--", commit,
                message="Git could not safely update the integration checkout. Resolve the reported conflict and retry.")
    if _head(root) != (commit, ref):
        raise ValueError("The integration branch changed during the merge. Inspect its current HEAD before retrying.")
    return commit
