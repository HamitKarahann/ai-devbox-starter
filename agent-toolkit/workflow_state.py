"""Project-local task records and coordinator assignment rules."""
from contextlib import contextmanager, suppress
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import uuid

from council import CANDIDATE, REPORT, Council, lock_run, run_path, wire_hash
from council_transport import PARTICIPANTS, git_worktree_roots
from storage import (RENAME_EXCHANGE, RENAME_NOREPLACE, check_path, encode,
                     file_info, matches_version, regular_version, rename_with_flags, set_metadata)
from workflow_workspace import ignore_case_paths, normalize_scope, overlaps


STATE_DIR = '.devbox-workflow'
STATE_FILE = 'state.json'
ROLES = ('researcher', 'architect', 'coder', 'reviewer', 'refactorer')
ACTIVE = {'in_progress', 'in_review'}
ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}')
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def project_root():
    root, primary = git_worktree_roots(linked=True)
    if root is None:
        raise ValueError('Run devbox-workflow inside the project Git checkout.')
    if primary is not None:
        raise ValueError(f'Run coordinator commands from the primary checkout at {primary}.')
    if (root / '.git').is_file():
        # An attached worktree's common directory can be a bare repository.
        # It has no primary checkout, so the shared discovery helper returns None.
        try:
            result = subprocess.run(['git', '-C', str(root), 'rev-parse', '--absolute-git-dir'],
                                    env=os.environ | {'PATH': os.defpath}, stdin=subprocess.DEVNULL,
                                    capture_output=True, check=True, timeout=5)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError('Cannot verify the primary Git checkout.') from exc
        git_dir = Path(os.fsdecode(result.stdout.removesuffix(b'\n')))
        if (git_dir / 'commondir').exists():
            raise ValueError('Workflow coordination requires a primary Git checkout.')
    return root.resolve(strict=True)


def read_json_at(directory, name):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f'Unexpected symlink at {name}. Restore the original file.') from exc
        raise
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f'{name} must be a regular file.')
        try:
            data = json.load(stream)
        except ValueError as exc:
            raise ValueError(f'{name} is not valid UTF-8 JSON.') from exc
        if os.fstat(fd).st_ctime_ns != info.st_ctime_ns:
            raise ValueError(f'{name} changed while it was read. Retry the command.')
        return data, info


def publish(directory, name, data, previous):
    # Use the open directory, even if its original name is redirected while
    # this command holds the ledger lock. Keep the displaced file until verified.
    anchor = Path('/proc/self/fd') / str(directory)
    target = anchor / name
    original = regular_version(target) if previous is not None else None
    current = file_info(target)
    if previous is not None and (original is None or current is None or not os.path.samestat(previous, current)
                                 or previous.st_ctime_ns != current.st_ctime_ns):
        raise ValueError(f'{name} changed outside the coordinator lock. Restore or reconcile it and retry.')
    staging = anchor / f'.state-{uuid.uuid4().hex}.tmp'
    fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    staged_info = os.fstat(fd)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            if previous is None:
                set_metadata(fd, 0o600, None, None, None)
            else:
                acl = original[-1]  # Last element of storage.regular_version is the access ACL.
                set_metadata(fd, stat.S_IMODE(previous.st_mode), previous.st_uid, previous.st_gid, acl)
            os.fsync(fd)
        if previous is None:
            try:
                rename_with_flags(staging, target, RENAME_NOREPLACE)
            except FileExistsError as exc:
                raise ValueError(f'{name} already exists. Preserve it and retry.') from exc
        else:
            staged = regular_version(staging)
            rename_with_flags(staging, target, RENAME_EXCHANGE)
            if matches_version(staging, original):
                staging.unlink()
            else:
                if matches_version(target, staged):
                    rename_with_flags(staging, target, RENAME_EXCHANGE)
                os.fsync(directory)
                raise ValueError(f'{name} changed during publication. Check the ledger and any retained entry '
                                 f'{staging.name}.')
        os.fsync(directory)
    finally:
        remaining = file_info(staging)
        if remaining is not None and os.path.samestat(remaining, staged_info):
            staging.unlink()


def check_tracked_metadata(root, *, ignore_case):
    def query(*args, expected_missing=False):
        try:
            result = subprocess.run(['git', '-C', str(root), *args],
                                    env=os.environ | {'PATH': os.defpath, 'GIT_OPTIONAL_LOCKS': '0'},
                                    stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError('Cannot check whether the workflow directory contains tracked project data.') from exc
        if result.returncode == 1 and expected_missing:
            return None
        if result.returncode:
            raise ValueError('Cannot check whether the workflow directory contains tracked project data.')
        return result.stdout

    scope = f':(top,{"icase," if ignore_case else ""}literal){STATE_DIR}'
    indexed = query('ls-files', '--cached', '-z', '--', scope)
    head = query('rev-parse', '--verify', '--quiet', 'HEAD', expected_missing=True)
    committed = query('ls-tree', '--name-only', '-z', head.strip().decode()) if head is not None else b''
    roots = map(os.fsdecode, committed.split(b'\0'))
    if indexed or any((name.casefold() if ignore_case else name) == STATE_DIR for name in roots):
        raise ValueError(f'{STATE_DIR} contains tracked project data. Move it out of this reserved directory first.')


def check_case_alias(parent, name, *, ignore_case):
    names = os.listdir(parent)
    aliases = [entry for entry in names if entry != name and entry.casefold() == name.casefold()]
    if aliases and (ignore_case or name not in names and file_info(Path('/proc/self/fd') / str(parent) / name)):
        raise ValueError(f'{aliases[0]} conflicts with the reserved workflow path {name}.')


def verify_ignore(directory):
    entries = set(os.listdir(directory))
    if '.gitignore' not in entries:
        if entries - {STATE_FILE}:
            raise ValueError(f'{STATE_DIR} already contains files. Move them before initializing the workflow.')
        return False
    fd = os.open('.gitignore', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode) or stream.read(3) != b'*\n':
            raise ValueError(f'{STATE_DIR}/.gitignore differs from the workflow exclusion. Move it before continuing.')
    return True


def check_directory(root, parent, directory):
    try:
        named = os.stat(STATE_DIR, dir_fd=parent, follow_symlinks=False)
        if os.path.samestat(named, os.fstat(directory)) and os.path.samestat(root.lstat(), os.fstat(parent)):
            return
    except FileNotFoundError:
        pass
    raise ValueError('The workflow directory changed during the command. Restore it and retry.')


@contextmanager
def ledger(root, *, write=False):
    """Serialize commands using the directory inode and publish state on success."""
    check_path(root)
    ignore_case = ignore_case_paths(root)
    check_tracked_metadata(root, ignore_case=ignore_case)
    parent = os.open(root, DIRECTORY_FLAGS)
    try:
        check_case_alias(parent, STATE_DIR, ignore_case=ignore_case)
        if write:
            with suppress(FileExistsError):
                os.mkdir(STATE_DIR, mode=0o700, dir_fd=parent)
            os.fsync(parent)
        try:
            directory = os.open(STATE_DIR, DIRECTORY_FLAGS, dir_fd=parent)
        except FileNotFoundError:
            if write:
                raise
            yield {'version': 1, 'tasks': {}}
            return
        except OSError as exc:
            if exc.errno in (errno.ENOTDIR, errno.ELOOP):
                raise ValueError(f'{root / STATE_DIR} must be a real directory.') from exc
            raise
        try:
            fcntl.flock(directory, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
            check_directory(root, parent, directory)
            check_case_alias(directory, STATE_FILE, ignore_case=ignore_case)
            state, previous = read_json_at(directory, STATE_FILE)
            if previous is None:
                state = {'version': 1, 'tasks': {}}
            if not isinstance(state, dict) or state.get('version') != 1 or not isinstance(state.get('tasks'), dict):
                raise ValueError(f'Unsupported workflow state in {root / STATE_DIR / STATE_FILE}.')
            if write:
                verify_ignore(directory)
            yield state
            if write:
                check_directory(root, parent, directory)
                check_tracked_metadata(root, ignore_case=ignore_case)
                if not verify_ignore(directory):
                    publish(directory, '.gitignore', b'*\n', None)
                publish(directory, STATE_FILE, encode(state), previous)
        finally:
            os.close(directory)
    finally:
        os.close(parent)


def validated_id(value, label):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise ValueError(f'Invalid {label} {value!r}. Use 1–64 ASCII letters, digits, underscores or hyphens, '
                         'starting with a letter or digit.')
    return value


def required_text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'Provide a nonempty {label}.')
    return value.strip()


def council_reference(root, supplied):
    arg = Path(supplied)
    path = run_path(root, arg.parent if arg.name == REPORT else arg)
    with lock_run(path):
        fd = os.open(path, DIRECTORY_FLAGS)
        try:
            state, _ = read_json_at(fd, 'state.json')
        finally:
            os.close(fd)
        if (not isinstance(state, dict) or state.get('version') != 1
                or state.get('project') != str(root) or state.get('run_id') != path.name):
            raise ValueError('Council run does not match this project or the supported archive version.')
        if state.get('status') != 'agreed' or state.get('pending_report') or state.get('in_flight'):
            raise ValueError('Link a finalized Council run with an agreed decision.')
        participants = state.get('participants', [])
        if (not isinstance(participants, list) or len(participants) < 2
                or any(name not in PARTICIPANTS for name in participants)
                or len(set(participants)) != len(participants)):
            raise ValueError('Council archive has invalid participants.')
        for key in ('artifacts', 'transport_files'):
            records = state.get(key)
            if not isinstance(records, dict) or any(
                Path(name).is_absolute() or '..' in Path(name).parts or not Path(name).parts
                or not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)
                for name, digest in records.items()
            ):
                raise ValueError('Council archive has invalid artifact names or digests.')
        records = state['artifacts']
        expected = {'brief.md', CANDIDATE + '.md', REPORT, *(f'{name}-vote.json' for name in participants)}
        report = path / REPORT
        if not expected <= records.keys() or wire_hash(report) != records[REPORT]:
            raise ValueError('Council decision materials are missing or its report changed.')
        council = Council(root, path, state)
        council.verify(live_inputs=False)
        if any(vote['verdict'] != 'accept' or vote['blocking_objections'] for vote in council.votes()):
            raise ValueError('Council archive contains a blocking vote.')
        return {'run_id': path.name, 'candidate_id': council.candidate_id(),
                'report': report.relative_to(root).as_posix(), 'report_sha256': records[REPORT]}


def add_task(root, state, task_id, title, paths, criteria, required_checks, dependencies, council=None):
    tasks = state['tasks']
    validated_id(task_id, 'task ID')
    if task_id in tasks:
        raise ValueError(f'Task {task_id} already exists.')
    paths = normalize_scope(root, paths)
    if not paths or not criteria or not required_checks:
        raise ValueError('Declare file ownership, an acceptance criterion and a required check.')
    criteria = {validated_id(key, 'acceptance criterion ID'): required_text(value, 'criterion description')
                for key, value in criteria.items()}
    checks = [validated_id(name, 'check name') for name in required_checks]
    if len(checks) != len(set(checks)):
        raise ValueError('Declare each required check once.')
    if len(dependencies) != len(set(dependencies)):
        raise ValueError('Declare each task dependency once.')
    for dependency in dependencies:
        if dependency not in tasks:
            raise ValueError(f'Declare dependency {dependency} before creating {task_id}.')
    task = {'id': task_id, 'title': required_text(title, 'task title'),
            'paths': paths, 'criteria': criteria, 'required_checks': checks, 'dependencies': list(dependencies),
            'status': 'planned', 'owner': None, 'role': None,
            'council': council_reference(root, council) if council is not None else None}
    tasks[task_id] = task
    return task


def assign_task(state, task, owner, role, *, ignore_case=False):
    owner = required_text(owner, 'task owner')
    if role not in ROLES:
        raise ValueError(f'Unknown role {role!r}. Choose from {", ".join(ROLES)}.')
    if task['status'] in ACTIVE and (task['owner'], task['role']) == (owner, role):
        return task
    if task['status'] != 'planned':
        raise ValueError(f'Task {task["id"]} is {task["status"]}. Assign a planned task.')
    tasks = state['tasks']
    blocked = [item for item in task['dependencies'] if tasks[item]['status'] != 'done']
    if blocked:
        raise ValueError(f'Task {task["id"]} waits for {", ".join(blocked)}.')
    active = [other for other in tasks.values() if other['status'] in ACTIVE]
    for other in active:
        for path in task['paths']:
            if any(overlaps(path, claimed, ignore_case=ignore_case) for claimed in other['paths']):
                raise ValueError(f'Task {other["id"]} owns a path overlapping {path}. Finish it before assigning '
                                 f'{task["id"]}.')
    if len(active) >= 5 or role == 'coder' and sum(other['role'] == 'coder' for other in active) >= 3:
        raise ValueError('Assignment exceeds the workflow limit of five active workers or three active coders.')
    task.update(owner=owner, role=role, status='in_progress')
    return task
