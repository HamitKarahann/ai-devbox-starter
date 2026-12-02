#!/usr/bin/python3
"""Coordinate feature work and verify the evidence for closing a task."""
import argparse
from contextlib import contextmanager, nullcontext
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import stat
import sys
import uuid

sys.dont_write_bytecode = True
from workflow_evidence import (accept_criterion, completion_blockers, record_review,
                               resolve_finding, run_check, snapshot)
from workflow_state import add_task, assign_task, ledger, project_root
from workflow_workspace import create_workspace, ignore_case_paths, integrate_workspace, verify_integrated_workspace


def parser():
    p = argparse.ArgumentParser(prog='devbox-workflow', description=__doc__)
    commands = p.add_subparsers(dest='action', required=True)

    def task_cmd(name, description):
        sub = commands.add_parser(name, help=description, description=description)
        sub.add_argument('task', metavar='TASK')
        return sub

    add = task_cmd('add', 'Plan a task with its ownership scope, acceptance criteria and required commands.')
    add.add_argument('--title', required=True)
    add.add_argument('--path', action='append', required=True, metavar='REPO_PATH')
    add.add_argument('--criterion', action='append', required=True, metavar='ID=DESCRIPTION')
    add.add_argument('--check', action='append', required=True, metavar='NAME=COMMAND')
    add.add_argument('--depends-on', action='append', default=[], metavar='TASK')
    add.add_argument('--council', metavar='RUN', help='Link an agreed decision in this project.')
    assign = task_cmd('assign', 'Assign a ready task to a worker without starting a model session.')
    assign.add_argument('--owner', required=True, help='Worker identity, e.g. codex-coder-1')
    assign.add_argument('--role', default='coder', choices=['researcher','architect','coder','reviewer','refactorer'])
    tree = task_cmd('worktree', 'Create a dedicated Git worktree for the assigned task.')
    tree.add_argument('--at', type=Path, required=True, help='New directory outside the checkout')
    task_cmd('integrate', 'Integrate the committed, in-scope changes from the task worktree.')
    task_cmd('submit', 'Freeze the integrated checkout for checks and independent review.')
    task_cmd('revise', 'Return a submitted task to its owner for further changes.')
    cancel = task_cmd('cancel', 'Release an unfinished task and retain its evidence and worktree.')
    cancel.add_argument('--reason', required=True)
    packet = task_cmd('handoff', 'Print a task packet for a native worker or a reviewer.')
    packet.add_argument('--for', dest='recipient', choices=['worker','reviewer'], default='worker')
    check = task_cmd('check', 'Run the declared check on the submitted checkout and record its exit status.')
    check.add_argument('name', metavar='CHECK')
    check.add_argument('--retry', action='store_true', help='Replace an interrupted attempt after inspecting its effects.')
    accept = task_cmd('accept', 'Record concrete evidence for one acceptance criterion.')
    accept.add_argument('criterion')
    accept.add_argument('--evidence', required=True)
    review = task_cmd('review', 'Record the independent review of the submitted checkout.')
    review.add_argument('--reviewer', required=True)
    review.add_argument('--verdict', choices=['approve','changes_requested'], required=True)
    review.add_argument('--finding', action='append', default=[], metavar='ID=DESCRIPTION')
    resolve = task_cmd('resolve', 'Record independent verification of a finding on the submitted checkout.')
    resolve.add_argument('finding')
    resolve.add_argument('--reviewer', required=True)
    resolve.add_argument('--evidence', required=True)
    for sub in (accept, review, resolve):
        sub.add_argument('--snapshot', required=True, help='Exact snapshot ID issued by submit.')
    task_cmd('complete', 'Close the task if the integrated snapshot satisfies every required gate.')
    status = commands.add_parser('status', help='Show task ownership, progress and completion evidence.')
    status.add_argument('task', metavar='TASK', nargs='?')
    status.add_argument('--json', action='store_true')
    commands.add_parser('guide', help='Print the workflow instructions.')
    return p


def pairs(values):
    result = {}
    for entry in values:
        name, sep, value = entry.partition('=')
        name, value = name.strip(), value.strip()
        if not sep or not name or not value or name in result:
            raise ValueError(f'Expected a distinct nonempty NAME=VALUE, got {entry!r}.')
        result[name] = value
    return result


def task_for(state, name):
    if name not in state['tasks']:
        raise ValueError(f'Unknown task {name!r}. Run devbox-workflow status.')
    return state['tasks'][name]


def require_status(task, *allowed):
    if task['status'] not in allowed:
        raise ValueError(f'{task["id"]} is {task["status"]}. Required state: {" or ".join(allowed)}.')


def integrated_snapshot(root, task):
    if task.get('worktree'):
        verify_integrated_workspace(root, task)
    return snapshot(root)


def current_submission(root, task, supplied=None):
    require_status(task, 'in_review')
    frozen = task['submitted_snapshot']
    if supplied is not None and supplied != frozen:
        raise ValueError('The supplied snapshot differs from the submitted snapshot. Inspect status and review the current code.')
    if integrated_snapshot(root, task) != frozen:
        raise ValueError('Code changed since submit. Integrate any changes and submit the current checkout again.')
    return frozen


def blockers(task, current):
    reasons = completion_blockers(task, current)
    if task.get('pending_checks'):
        reasons.append('Unfinished check attempts: ' + ', '.join(task['pending_checks']))
    return reasons


def task_view(root, task):
    view = dict(task)
    if task['status'] == 'in_review':
        try:
            actual = integrated_snapshot(root, task)
            view['blockers'] = blockers(task, actual)
            if actual != task['submitted_snapshot']:
                view['blockers'].insert(0, 'Code changed since submit. Submit and review the current checkout.')
        except (OSError, RuntimeError, ValueError) as exc:
            view['blockers'] = [str(exc)]
    return view


def describe(task):
    print(f"{task['id']} [{task['status']}] {task['title']}")
    print(f"Owner: {task.get('owner') or 'unassigned'}   Role: {task.get('role') or 'unassigned'}")
    print('Paths: ' + ', '.join(task['paths']))
    if task['dependencies']:
        print('Dependencies: ' + ', '.join(task['dependencies']))
    if task.get('council'):
        print('Council: ' + task['council']['candidate_id'])
    if task.get('worktree'):
        print('Worktree: ' + task['worktree']['path'])
    if task.get('submitted_snapshot'):
        print('Submitted snapshot: ' + task['submitted_snapshot'])
    for key, criterion in task['criteria'].items():
        attestation = task.get('acceptance', {}).get(key, {})
        print(f"Criterion {key}: {criterion} | {attestation.get('evidence', 'awaiting evidence')}")
    for name in task['required_checks']:
        history = task.get('checks', {}).get(name, [])
        result = 'not run' if not history else f"exit {history[-1]['exit_code']}"
        if name in task.get('pending_checks', {}):
            result = 'attempt pending'
        print(f"Check {name}: {shlex.join(task['check_commands'][name])} | {result}")
    for review in task.get('reviews', []):
        print(f"Review: {review['reviewer']} {review['verdict']} {review['snapshot']}")
    for key, finding in task.get('findings', {}).items():
        print(f"Finding {key}: {finding['status']} | {finding['description']}")
    for reason in task.get('blockers', []):
        print('Pending: ' + reason)
    if task.get('completed_snapshot'):
        print('Completed snapshot: ' + task['completed_snapshot'])
    if task.get('cancel_reason'):
        print('Cancelled: ' + task['cancel_reason'])


def handoff(root, task, recipient):
    review = recipient == 'reviewer'
    if review:
        current_submission(root, task)
    else:
        require_status(task, 'in_progress')
    role = 'reviewer' if review else task['role']
    print(f"Role: devbox-{role}\nTask: {task['id']} — {task['title']}")
    print('Working directory: ' + (str(root) if review else task.get('worktree', {}).get('path', str(root))))
    if review:
        print('Review this exact integrated snapshot: ' + task['submitted_snapshot'])
        print('Return a verdict, evidence, and stable IDs for actionable findings to the coordinator.')
    else:
        print('Owned paths: ' + ', '.join(task['paths']))
        print('Return changed files, check results, unresolved issues and limitations to the coordinator.')
    for name, criterion in task['criteria'].items():
        print(f'{name}: {criterion}')
    for name, command in task['check_commands'].items():
        print(f'Check {name}: {shlex.join(command)}')
    if task.get('council'):
        print('Decision: ' + task['council']['candidate_id'])
    for key, finding in task.get('findings', {}).items():
        if finding['status'] != 'closed':
            print(f"Finding {key}: {finding['description']}")
    print('The coordinator alone updates the task record.')


@contextmanager
def check_lock(root, task_id):
    # The file persists. The kernel releases the lock if this coordinator exits.
    filename = 'check-' + hashlib.sha256(task_id.encode()).hexdigest() + '.lock'
    directory = os.open(root / '.devbox-workflow', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(filename, os.O_CREAT | os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('The task check lock must be a regular file.')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(f'A check is already running for {task_id}.') from None
        yield fd
    finally:
        os.close(fd)


def execute_check(root, args):
    # Validate the task ID from the ledger before using it in a file name.
    with ledger(root) as state:
        task_for(state, args.task)
    with check_lock(root, args.task) as lock_fd:
        token = uuid.uuid4().hex
        with ledger(root, write=True) as state:
            task = task_for(state, args.task)
            frozen = current_submission(root, task)
            if args.name not in task['check_commands']:
                raise ValueError(f'Unknown required check {args.name!r}.')
            pending = task.setdefault('pending_checks', {})
            if args.name in pending and not args.retry:
                raise ValueError('Previous check was interrupted. Inspect its effects before using --retry.')
            pending[args.name] = token
            argv = task['check_commands'][args.name]
        # Keep the project ledger accessible to status and to the check itself.
        try:
            result = run_check(root, task, args.name, argv, expected_snapshot=frozen, lock_fd=lock_fd)
        except ValueError:
            # Pre-dispatch validation failed before a command was launched.
            with ledger(root, write=True) as state:
                current = task_for(state, args.task)
                if current['pending_checks'].get(args.name) == token:
                    del current['pending_checks'][args.name]
            raise
        entry = task['checks'][args.name][-1]
        if entry['error']:
            print(entry['error'], file=sys.stderr)
        with ledger(root, write=True) as state:
            updated = task_for(state, args.task)
            if updated.get('pending_checks', {}).get(args.name) != token:
                raise ValueError('Check reservation changed. Inspect the task before repeating the command.')
            updated.setdefault('checks', {}).setdefault(args.name, []).append(entry)
            del updated['pending_checks'][args.name]
            if entry['snapshot'] != frozen or updated.get('submitted_snapshot') != frozen:
                print('The check ran on a different snapshot. Submit and verify again.', file=sys.stderr)
                result = result or 1
        return result


def update(root, state, args):
    action = args.action
    if action == 'add':
        commands = {name: shlex.split(command) for name, command in pairs(args.check).items()}
        if not all(argv and argv[0] for argv in commands.values()):
            raise ValueError('A check requires an executable.')
        task = add_task(root, state, args.task, args.title, args.path, pairs(args.criterion),
                        list(commands), args.depends_on, args.council)
        task['check_commands'] = commands
        return task
    task = task_for(state, args.task)
    if action == 'assign':
        assign_task(state, task, args.owner, args.role, ignore_case=ignore_case_paths(root))
    elif action in ('worktree', 'integrate'):
        require_status(task, 'in_progress')
        if action == 'worktree':
            task['worktree'] = create_workspace(root, task, args.at)
        else:
            if not task.get('worktree'):
                raise ValueError('This task has no managed worktree.')
            task['integrated_commit'] = integrate_workspace(root, task)
    elif action == 'submit':
        require_status(task, 'in_progress', 'in_review')
        task['submitted_snapshot'] = integrated_snapshot(root, task)
        task['status'] = 'in_review'
    elif action == 'revise':
        require_status(task, 'in_review')
        task['status'] = 'in_progress'
    elif action == 'cancel':
        require_status(task, 'planned', 'in_progress', 'in_review')
        if not args.reason.strip():
            raise ValueError('Record the reason for cancelling the task.')
        task.update(status='cancelled', cancel_reason=args.reason.strip())
    elif action == 'complete' and task['status'] == 'done':
        return task  # A completed snapshot remains a historical record.
    else:
        frozen = current_submission(root, task, getattr(args, 'snapshot', None))
        if action == 'accept':
            accept_criterion(task, args.criterion, args.evidence, frozen)
        elif action == 'review':
            findings = [dict(id=k, description=v) for k, v in pairs(args.finding).items()]
            record_review(task, args.reviewer, frozen, args.verdict, findings)
            if args.verdict == 'changes_requested':
                task['status'] = 'in_progress'
        elif action == 'resolve':
            resolve_finding(task, args.finding, args.reviewer, args.evidence, frozen)
        elif action == 'complete':
            reasons = blockers(task, frozen)
            if reasons:
                raise ValueError('Cannot complete ' + task['id'] + ':\n  ' + '\n  '.join(reasons))
            task['completed_snapshot'] = frozen
            task['status'] = 'done'
    return task


def main(argv=None):
    args = parser().parse_args(argv)
    if args.action == 'guide':
        print((Path(__file__).resolve().parent / 'workflows/feature-development.md').read_text(), end='')
        return 0
    root = project_root()
    if args.action == 'check':
        return execute_check(root, args)
    writable = args.action not in ('status', 'handoff')
    with ledger(root, write=writable) as state:
        if args.action == 'status':
            if args.task is None:
                summary = [{k: t[k] for k in ('id', 'title', 'status', 'owner', 'dependencies')}
                           for t in state['tasks'].values()]
                if args.json:
                    print(json.dumps(summary, ensure_ascii=False))
                else:
                    for t in summary:
                        print(f"{t['id']} [{t['status']}] {t['owner'] or 'unassigned'} — {t['title']}")
                    if not summary:
                        print('No tasks in this project.')
            else:
                view = task_view(root, task_for(state, args.task))
                if args.json:
                    print(json.dumps(view, ensure_ascii=False, indent=2))
                else:
                    describe(view)
        elif args.action == 'handoff':
            handoff(root, task_for(state, args.task), args.recipient)
        else:
            changes_scope = args.action in ('submit', 'cancel', 'revise', 'integrate', 'worktree') or (
                args.action == 'review' and args.verdict == 'changes_requested')
            if changes_scope:
                task_for(state, args.task)
            guard = check_lock(root, args.task) if changes_scope else nullcontext()
            with guard:
                changed = update(root, state, args)
            result = f"{changed['id']} {changed['status']}"
            if args.action == 'submit':
                result = changed['submitted_snapshot']
            elif args.action == 'worktree':
                result = changed['worktree']['path']
            elif args.action == 'integrate':
                result = changed['integrated_commit']
    if writable:
        print(result)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError) as exc:
        sys.exit(f'devbox-workflow: {exc}')
