"""Record verification against the integrated Git checkout."""

import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import sys


_STATE_PATH = b".devbox-workflow"
_SNAPSHOT = re.compile(r"sha256:[a-f0-9]{64}")
_GIT_REDIRECTS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                  "GIT_NAMESPACE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")


def _git(root, *args, allow_missing=False):
    try:
        result = subprocess.run(["git", "--no-optional-locks", "-C", root, *args], capture_output=True)
    except OSError as exc:
        raise ValueError(f"Cannot inspect Git checkout: {exc}") from exc
    if result.returncode == 0 or (allow_missing and result.returncode == 1 and not result.stderr):
        return result.stdout
    detail = result.stderr.decode(errors="replace").strip()
    raise ValueError(f"Cannot inspect Git checkout with {args[0]}: {detail or result.returncode}")


def _project_path(path):
    return path.split(b"/", 1)[0] != _STATE_PATH


def _git_state(root):
    head = _git(root, "rev-parse", "--verify", "--quiet", "HEAD", allow_missing=True).strip()
    index = _git(root, "ls-files", "--stage", "--full-name", "-z").split(b"\0")
    staged = {}
    for entry in filter(None, index):
        metadata, path = entry.split(b"\t", 1)
        if not _project_path(path):
            continue
        mode, _, stage = metadata.split(b" ")
        if stage != b"0":
            raise ValueError(f"Resolve the index conflict before recording evidence: {os.fsdecode(path)!r}")
        if mode == b"160000":
            raise ValueError(f"Workflow snapshots do not support Git submodules: {os.fsdecode(path)!r}")
        staged[path] = metadata
    others = _git(root, "ls-files", "--others", "--exclude-standard", "--full-name", "-z").split(b"\0")
    untracked = {path for path in others if path and _project_path(path)}
    return head, staged, untracked


def _committed_paths(root, head):
    if not head:
        return set()
    committed = set()
    entries = _git(root, "ls-tree", "-r", "--full-tree", "-z", os.fsdecode(head)).split(b"\0")
    for entry in filter(None, entries):
        metadata, path = entry.split(b"\t", 1)
        # A gitlink removed from the index is no longer a submodule. Git's
        # untracked listing still detects any nested checkout it left behind.
        if not metadata.startswith(b"160000 ") and _project_path(path):
            committed.add(path)
    return committed


def _signature(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _stat(path):
    try:
        info = path.lstat()
        # A file replaced by a directory is deleted as far as Git is concerned.
        return None if stat.S_ISDIR(info.st_mode) else _signature(info)
    except (FileNotFoundError, NotADirectoryError):
        return None


def _file_state(root, name):
    if name.endswith(b"/"):
        raise ValueError(f"Nested Git checkout in workflow snapshot: {os.fsdecode(name)!r}")
    path = root / os.fsdecode(name)
    if path.parent.resolve() != path.parent:
        raise ValueError(f"A parent directory is a symlink: {os.fsdecode(name)!r}")
    stamp = _stat(path)
    if stamp is None:
        return None, b"missing"
    mode = stamp[2]
    if stat.S_ISLNK(mode):
        content = os.readlink(os.fsencode(path))
        kind = b"symlink"
    elif stat.S_ISREG(mode):
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path, flags), "rb") as stream:
            if _signature(os.fstat(stream.fileno())) != stamp:
                raise ValueError(f"File changed while taking snapshot: {os.fsdecode(name)!r}")
            content = hashlib.file_digest(stream, "sha256").digest()
            if _signature(os.fstat(stream.fileno())) != stamp:
                raise ValueError(f"File changed while taking snapshot: {os.fsdecode(name)!r}")
        kind = b"file"
    else:
        raise ValueError(f"Unsupported file in workflow snapshot: {os.fsdecode(name)!r}")
    return stamp, kind + b" " + str(stat.S_IMODE(mode)).encode() + b" " + content


def _add_field(digest, value):
    digest.update(len(value).to_bytes(8, "big"))
    digest.update(value)


def _snapshot(root):
    if any(os.environ.get(key) for key in _GIT_REDIRECTS):
        raise ValueError("Use the integrated checkout directly when recording workflow evidence.")
    root = Path(root).resolve()
    top = Path(os.fsdecode(_git(root, "rev-parse", "--show-toplevel").removesuffix(b"\n"))).resolve()
    if top != root:
        raise ValueError(f"Take the workflow snapshot at the project root: {top}")
    git_state = _git_state(root)
    head, staged, untracked = git_state
    digest = hashlib.sha256(b"devbox-workflow-snapshot-v1")
    _add_field(digest, head)
    names = sorted(staged.keys() | untracked | _committed_paths(root, head))
    stamps = {}
    try:
        for name in names:
            stamp, content = _file_state(root, name)
            stamps[name] = stamp
            _add_field(digest, name)
            _add_field(digest, staged.get(name, b""))
            _add_field(digest, content)
        if git_state != _git_state(root):
            raise ValueError("Git state changed while taking a workflow snapshot. Retry from a stable checkout.")
        for name, stamp in stamps.items():
            path = root / os.fsdecode(name)
            if path.parent.resolve() != path.parent or _stat(path) != stamp:
                raise ValueError(f"File changed while taking snapshot: {os.fsdecode(name)!r}")
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Cannot verify workflow snapshot: {exc}") from exc
    return "sha256:" + digest.hexdigest(), stamps


def snapshot(root: Path) -> str:
    """Identify HEAD, the staged index and the effective project files."""
    return _snapshot(root)[0]


def _nonempty(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} is required.")
    return value.strip()


def _validate_snapshot(snapshot_id):
    if not isinstance(snapshot_id, str) or not _SNAPSHOT.fullmatch(snapshot_id):
        raise ValueError("Use the SHA-256 snapshot ID printed by devbox-workflow.")


def run_check(root, task, name, argv, *, expected_snapshot=None, lock_fd=None):
    """Run a declared check and record its real exit status and snapshot."""
    if name not in task["required_checks"]:
        raise ValueError(f"Unknown required check {name!r}.")
    if (not isinstance(argv, (list, tuple)) or not argv or not argv[0]
            or any(not isinstance(arg, str) or "\0" in arg for arg in argv)):
        raise ValueError("Supply the check command and its arguments.")
    argv = list(argv)
    expected = task.get("check_commands", {}).get(name)
    if expected is not None and argv != expected:
        raise ValueError(f"Check {name!r} must run its declared command: {expected!r}.")
    before, before_stamps = _snapshot(root)
    if expected_snapshot is not None and before != expected_snapshot:
        raise ValueError("The integrated checkout changed before the check could run.")
    problem = None
    try:
        for stream in (sys.stdout, sys.stderr):
            stream.flush()
        # Keep the assignment locked if the coordinator exits while the command is still running.
        exit_code = subprocess.run(argv, cwd=root, pass_fds=() if lock_fd is None else (lock_fd,)).returncode
    except FileNotFoundError as exc:
        exit_code, problem = 127, str(exc)
    except OSError as exc:
        exit_code, problem = 126, str(exc)
    except KeyboardInterrupt:
        exit_code, problem = 130, "Check interrupted."
    try:
        after, after_stamps = _snapshot(root)
    except ValueError as exc:
        after = None
        after_stamps = None
        if problem is None:
            problem = str(exc)
    if (before != after or before_stamps != after_stamps) and problem is None:
        problem = "The integrated checkout changed during the check."
    task.setdefault("checks", {}).setdefault(name, []).append({
        "argv": argv, "exit_code": exit_code, "snapshot": before, "after_snapshot": after, "error": problem,
    })
    # subprocess reports a negative signal number. Use the familiar shell
    # status for the CLI while retaining the raw number in the evidence.
    if exit_code < 0:
        return 128 - exit_code
    return exit_code or int(problem is not None)


def accept_criterion(task, criterion_id, evidence, snapshot_id):
    _validate_snapshot(snapshot_id)
    if criterion_id not in task["criteria"]:
        raise ValueError(f"Unknown acceptance criterion {criterion_id!r}.")
    evidence = _nonempty(evidence, "Acceptance evidence")
    task.setdefault("acceptance", {})[criterion_id] = {"evidence": evidence, "snapshot": snapshot_id}


def _independent_reviewer(task, reviewer):
    reviewer = _nonempty(reviewer, "Reviewer identity")
    names = [task.get("owner"), *task.get("contributors", [])]
    if any(name and reviewer.casefold() == name.strip().casefold() for name in names):
        raise ValueError("Use an independent reviewer who did not implement the task.")
    return reviewer


def record_review(task, reviewer, snapshot_id, verdict, findings):
    _validate_snapshot(snapshot_id)
    reviewer = _independent_reviewer(task, reviewer)
    if verdict not in {"approve", "changes_requested"}:
        raise ValueError("Review verdict must be approve or changes_requested.")
    if not isinstance(findings, (list, tuple)):
        raise ValueError("Supply a list of review findings.")
    if (verdict == "approve" and findings) or (verdict == "changes_requested" and not findings):
        raise ValueError("A changes_requested review needs at least one finding; an approval has none.")
    reported = {}
    for finding in findings:
        if not isinstance(finding, dict):
            raise ValueError("Each finding needs an ID and a description.")
        finding_id = _nonempty(finding.get("id"), "Finding ID")
        if finding_id in reported:
            raise ValueError(f"Duplicate finding ID {finding_id!r}.")
        reported[finding_id] = _nonempty(finding.get("description"), "Finding description")
    ledger = task.setdefault("findings", {})
    for finding_id, description in reported.items():
        entry = ledger.setdefault(finding_id, {"description": description, "opened_by": reviewer,
                                               "opened_at": snapshot_id, "history": []})
        entry.update(description=description, status="open")
        entry["history"].append({"reviewer": reviewer, "snapshot": snapshot_id, "status": "open",
                                 "description": description})
    task.setdefault("reviews", []).append({
        "reviewer": reviewer, "snapshot": snapshot_id, "verdict": verdict,
        "findings": [{"id": key, "description": value} for key, value in reported.items()],
    })


def resolve_finding(task, finding_id, reviewer, evidence, snapshot_id):
    _validate_snapshot(snapshot_id)
    reviewer = _independent_reviewer(task, reviewer)
    evidence = _nonempty(evidence, "Reviewer verification")
    entry = task.get("findings", {}).get(finding_id)
    if not entry or entry["status"] != "open":
        raise ValueError(f"No open review finding {finding_id!r}.")
    entry["status"] = "closed"
    entry["history"].append({"reviewer": reviewer, "snapshot": snapshot_id, "status": "closed",
                             "evidence": evidence})


def completion_blockers(task, snapshot_id):
    """Describe all evidence missing or invalid for the supplied snapshot."""
    _validate_snapshot(snapshot_id)
    blockers = []
    for criterion in task["criteria"]:
        accepted = task.get("acceptance", {}).get(criterion)
        if accepted is None:
            blockers.append(f"Acceptance criterion {criterion!r} needs evidence.")
        elif accepted["snapshot"] != snapshot_id:
            blockers.append(f"Acceptance criterion {criterion!r} needs evidence for this snapshot.")
    for name in task["required_checks"]:
        history = task.get("checks", {}).get(name)
        if not history:
            blockers.append(f"Required check {name!r} has not run.")
            continue
        last = history[-1]
        if last["snapshot"] != snapshot_id or last["after_snapshot"] != snapshot_id:
            blockers.append(f"Required check {name!r} needs a run on this snapshot.")
        elif last["argv"] != task.get("check_commands", {}).get(name, last["argv"]):
            blockers.append(f"Required check {name!r} needs a run of the declared command.")
        elif last["exit_code"] != 0:
            blockers.append(f"Required check {name!r} failed (exit {last['exit_code']}).")
        elif last["error"] is not None:
            blockers.append(f"Required check {name!r} did not verify this snapshot. {last['error']}")
    reviews = task.get("reviews", [])
    if not reviews or reviews[-1]["snapshot"] != snapshot_id or reviews[-1]["verdict"] != "approve":
        blockers.append("An independent approval for this snapshot is required.")
    else:
        try:
            _independent_reviewer(task, reviews[-1]["reviewer"])
        except ValueError:
            blockers.append("An independent approval for this snapshot is required.")
    for finding_id, finding in task.get("findings", {}).items():
        if finding["status"] != "closed":
            blockers.append(f"Review finding {finding_id!r} is open.")
        else:
            try:
                _independent_reviewer(task, finding["history"][-1]["reviewer"])
            except ValueError:
                blockers.append(f"Review finding {finding_id!r} needs independent verification.")
    return blockers
