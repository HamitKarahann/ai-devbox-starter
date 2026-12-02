from contextlib import chdir, redirect_stderr, redirect_stdout
import errno
import io
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

TOOL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOL))
import council
import workflow_state
from workflow_state import add_task, assign_task, council_reference, ledger, project_root
from workflow_workspace import ignore_case_paths


class WorkflowState(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='workflow project ')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.git('init', '-q')
        self.folder = self.root / '.devbox-workflow'
        self.state = {'version': 1, 'tasks': {}}

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.root), '-c', 'commit.gpgsign=false',
                               '-c', 'core.hooksPath=/dev/null', '-c', 'user.name=Fixture',
                               '-c', 'user.email=fixture@example.invalid', *args],
                              capture_output=True, check=True)

    def add(self, task_id, *paths, dependencies=(), state=None, council_run=None):
        return add_task(self.root, self.state if state is None else state, task_id, 'Feature title', list(paths),
                        {'AC-1': 'The feature gives the expected result.'}, ['unit'], dependencies, council_run)

    def test_ledger_readonly_and_failed_writes_preserve_original_bytes(self):
        with ledger(self.root) as state:
            self.assertEqual(state, self.state)
        self.assertFalse(self.folder.exists())
        with self.assertRaisesRegex(ValueError, 'transaction failed'), ledger(self.root, write=True) as state:
            self.add('discarded', 'src', state=state)
            raise ValueError('transaction failed')
        record = self.folder / 'state.json'
        self.assertFalse(record.exists())
        with ledger(self.root, write=True) as state:
            self.add('retained', 'src', state=state)
        original = record.read_bytes()
        with self.assertRaisesRegex(ValueError, 'transaction failed'), ledger(self.root, write=True) as state:
            state['tasks'].clear()
            raise ValueError('transaction failed')
        self.assertEqual(record.read_bytes(), original)
        self.assertEqual(record.stat().st_mode & 0o777, 0o600)

    def test_mutating_commands_serialize_without_losing_tasks(self):
        script = '''
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from workflow_state import ledger
with ledger(Path(sys.argv[2]), write=True) as state:
    assert 'first' in state['tasks']
    state['tasks']['second'] = {'id': 'second'}
'''
        with ledger(self.root, write=True) as state:
            worker = subprocess.Popen([sys.executable, '-B', '-c', script, str(TOOL), str(self.root)],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.add('first', 'src', state=state)
        with worker:
            _, stderr = worker.communicate(timeout=10)
        self.assertEqual(worker.returncode, 0, stderr.decode())
        with ledger(self.root) as state:
            self.assertEqual(set(state['tasks']), {'first', 'second'})

    def test_ledger_refuses_redirected_directory_and_state_file(self):
        target = self.root / 'other'
        target.mkdir()
        outside = target / 'state.json'
        outside.write_text(json.dumps(self.state))
        original = outside.read_bytes()
        self.folder.symlink_to(target, target_is_directory=True)
        for write in (False, True):
            with self.assertRaisesRegex(ValueError, 'real directory'), ledger(self.root, write=write):
                self.fail('Ledger should reject the redirected directory')
        self.folder.unlink()
        self.folder.mkdir()
        (self.folder / 'state.json').symlink_to(outside)
        with self.assertRaisesRegex(ValueError, 'symlink'), ledger(self.root, write=True):
            self.fail('Ledger should reject the redirected file')
        self.assertEqual(outside.read_bytes(), original)

    def test_ledger_preserves_outside_write_and_refuses_directory_swap(self):
        record = self.folder / 'state.json'
        with ledger(self.root, write=True) as state:
            self.add('existing', 'src', state=state)
        with self.assertRaisesRegex(ValueError, 'outside the coordinator lock'):
            with ledger(self.root, write=True):
                record.write_text(json.dumps({'version': 1, 'tasks': {'outside': {}}}))
        self.assertIn('outside', json.loads(record.read_text())['tasks'])
        replacement = self.root / 'replacement'
        with self.assertRaisesRegex(ValueError, 'directory changed'), ledger(self.root, write=True):
            self.folder.rename(replacement)
            self.folder.mkdir()
        self.assertFalse(record.exists())
        self.assertIn('outside', json.loads((replacement / 'state.json').read_text())['tasks'])

    def test_ledger_preserves_an_edit_at_the_guarded_rename(self):
        with ledger(self.root, write=True) as state:
            self.add('existing', 'src', state=state)
        record = self.folder / 'state.json'
        concurrent = '{"version": 1, "tasks": {"edited": {}}}'
        rename = workflow_state.rename_with_flags
        fired = False

        def race(source, target, flags):
            nonlocal fired
            if target.name == 'state.json' and not fired:
                record.write_text(concurrent)
                fired = True
            rename(source, target, flags)

        with patch.object(workflow_state, 'rename_with_flags', side_effect=race):
            with self.assertRaisesRegex(ValueError, 'changed during publication'), ledger(self.root, write=True) as state:
                self.add('attempted', 'other', state=state)
        self.assertTrue(fired)
        self.assertEqual(record.read_text(), concurrent)

    def test_ledger_preserves_access_acl(self):
        with ledger(self.root, write=True):
            pass
        target = self.folder / 'state.json'
        no_id = 0xffffffff
        entries = [(1, 6, no_id), (2, 4, 65534), (4, 0, no_id), (16, 4, no_id), (32, 0, no_id)]
        acl = struct.pack('<I', 2) + b''.join(struct.pack('<HHI', *entry) for entry in entries)
        try:
            os.setxattr(target, 'system.posix_acl_access', acl)
        except OSError as exc:
            if exc.errno == errno.ENOTSUP:
                self.skipTest('The temporary filesystem does not support POSIX access ACLs.')
            raise
        mode = target.stat().st_mode
        with ledger(self.root, write=True) as state:
            self.add('T-1', 'src', state=state)
        self.assertEqual(os.getxattr(target, 'system.posix_acl_access'), acl)
        self.assertEqual(target.stat().st_mode, mode)

    def test_workflow_metadata_stays_out_of_git_add_all(self):
        with ledger(self.root, write=True) as state:
            self.add('T-1', 'src', state=state)
        self.assertEqual((self.folder / '.gitignore').read_bytes(), b'*\n')
        (self.folder / 'check-T-1.lock').touch()
        (self.root / 'project.txt').write_text('Track project work')
        self.git('add', '-A')
        self.assertEqual(self.git('ls-files').stdout, b'project.txt\n')
        with ledger(self.root) as state:
            self.assertIn('T-1', state['tasks'])

    def test_rejects_staged_and_previously_committed_metadata(self):
        self.folder.mkdir()
        tracked = self.folder / 'state.json'
        tracked.write_text(json.dumps(self.state))
        original = tracked.read_bytes()
        self.git('add', '-A')
        for write in (False, True):
            with self.assertRaisesRegex(ValueError, 'tracked project data'), ledger(self.root, write=write):
                self.fail('The staged user file cannot serve as workflow metadata')
        self.git('commit', '-qm', 'Preserve the original project data')
        self.git('rm', '-r', '--cached', '.devbox-workflow')
        with self.assertRaisesRegex(ValueError, 'tracked project data'), ledger(self.root, write=True):
            self.fail('The committed file remains tracked until the staged removal is committed')
        self.assertEqual(tracked.read_bytes(), original)
        self.assertFalse((self.folder / '.gitignore').exists())

    def test_rejects_case_aliased_metadata_for_case_insensitive_checkouts(self):
        self.git('config', 'core.ignoreCase', 'true')
        alias = self.root / '.DEVBOX-WORKFLOW'
        alias.mkdir()
        (alias / 'local.txt').write_text('User data')
        with self.assertRaisesRegex(ValueError, 'conflicts with the reserved'), ledger(self.root, write=True):
            self.fail('The alias must remain separate from workflow state')
        self.assertFalse(self.folder.exists())
        self.git('add', '-A')
        with self.assertRaisesRegex(ValueError, 'tracked project data'), ledger(self.root):
            self.fail('The staged alias is tracked data')
        self.git('config', 'core.ignoreCase', 'false')
        with ledger(self.root, write=True) as state:
            self.add('T-1', 'src', state=state)
        self.assertEqual((alias / 'local.txt').read_text(), 'User data')

    def test_find_project_from_subdirectory_and_reject_linked_worktree(self):
        src = self.root / 'src'
        src.mkdir()
        with chdir(src):
            self.assertEqual(project_root(), self.root)
        self.git('commit', '--allow-empty', '-qm', 'base')
        secondary = self.root / 'linked checkout'
        self.git('worktree', 'add', '-q', '--detach', str(secondary))
        with chdir(secondary), self.assertRaisesRegex(ValueError, 'primary checkout'):
            project_root()

    def test_assignment_honors_dependencies_exclusive_paths_and_capacity(self):
        first = self.add('T-1', 'src/auth')
        dependent = self.add('T-2', 'config', dependencies=['T-1'])
        conflicting = self.add('T-3', 'src/auth/middleware.py')
        sibling = self.add('T-4', 'src/authentication')
        assign_task(self.state, first, 'worker-1', 'coder')
        with self.assertRaisesRegex(ValueError, 'waits for T-1'):
            assign_task(self.state, dependent, 'worker-2', 'coder')
        first['status'] = 'in_review'
        with self.assertRaisesRegex(ValueError, 'T-1 owns a path'):
            assign_task(self.state, conflicting, 'worker-2', 'coder')
        self.assertEqual(assign_task(self.state, first, 'worker-1', 'coder')['status'], 'in_review')
        assign_task(self.state, sibling, 'worker-2', 'coder')
        assign_task(self.state, self.add('T-5', 'tests'), 'worker-3', 'coder')
        with self.assertRaisesRegex(ValueError, 'three active coders'):
            assign_task(self.state, self.add('T-6', 'docs'), 'worker-4', 'coder')
        assign_task(self.state, self.add('T-7', 'assets'), 'worker-4', 'architect')
        assign_task(self.state, self.add('T-8', 'examples'), 'worker-5', 'researcher')
        with self.assertRaisesRegex(ValueError, 'five active workers'):
            assign_task(self.state, self.add('T-9', 'build'), 'worker-6', 'reviewer')
        first['status'] = 'done'
        assign_task(self.state, dependent, 'worker-6', 'coder')
        self.assertEqual(dependent['owner'], 'worker-6')

    def test_assignment_respects_git_path_case_configuration(self):
        self.git('config', 'core.ignoreCase', 'true')
        first = self.add('T-upper', 'src/Account')
        second = self.add('T-lower', 'src/account/view.py')
        assign_task(self.state, first, 'worker-1', 'coder', ignore_case=ignore_case_paths(self.root))
        with self.assertRaisesRegex(ValueError, 'T-upper owns a path'):
            assign_task(self.state, second, 'worker-2', 'coder', ignore_case=ignore_case_paths(self.root))
        self.git('config', 'core.ignoreCase', 'false')
        assign_task(self.state, second, 'worker-2', 'coder', ignore_case=ignore_case_paths(self.root))
        self.assertEqual(second['status'], 'in_progress')

    def test_declaration_rejects_invalid_ids_and_missing_criteria_or_dependencies(self):
        self.add('T-1', 'first.py')
        for task_id, message in (('../T', 'Invalid task ID'), ('T-1', 'already exists')):
            with self.subTest(task_id=task_id), self.assertRaisesRegex(ValueError, message):
                self.add(task_id, 'other.py')
        with self.assertRaisesRegex(ValueError, 'before creating'):
            self.add('T-2', 'other.py', dependencies=['missing'])
        for criteria, checks in (({}, ['unit']), ({'AC-1': ' '}, ['unit']), ({'AC-1': 'Works'}, [])):
            with self.subTest(criteria=criteria, checks=checks), self.assertRaises(ValueError):
                add_task(self.root, self.state, 'T-2', 'Demo', ['other.py'], criteria, checks, [])
        self.assertEqual(set(self.state['tasks']), {'T-1'})

    def test_links_complete_council_archive_readonly_and_rejects_tampering(self):
        (self.root / 'brief.md').write_text('Choose the order for a local migration.')
        candidate = self.root / 'candidate.md'
        candidate.write_text('Migrate a small batch first.')

        def participant(name, packet, artifacts, timeout, *, before_dispatch):
            before_dispatch()
            artifacts.mkdir()
            if artifacts.name.startswith('3-'):
                candidate_id = re.search(r'candidate_id \("([^"]+)"\)', packet)[1]
                reply = json.dumps(dict(participant=name, candidate_id=candidate_id, verdict='accept',
                                        reason='The batch permits a rehearsal.', blocking_objections=[]))
            else:
                reply = 'A sample migration is worth rehearing with the other participant.'
            (artifacts / 'stdout').write_text(reply)
            (artifacts / 'stderr').write_text('')
            return reply

        eligibility = dict(available=True, automatic=True, version='fixture', reason='')
        with (chdir(self.root), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()),
              patch.object(council, 'probe', return_value=eligibility),
              patch.object(council, 'run_participant', side_effect=participant)):
            self.assertEqual(council.main(['start', '--brief', 'brief.md']), 0)
            run = next((self.root / 'decisions').iterdir())
            self.assertEqual(council.main(['review', str(run)]), 0)
            self.assertEqual(council.main(['vote', str(run), '--candidate', str(candidate)]), 0)
            with self.assertRaisesRegex(ValueError, 'finalized Council'):
                self.add('T-waiting', 'src', council_run=run)
            self.assertEqual(council.main(['finalize', str(run), '--verdict', 'agreed',
                                           '--reason', 'Both votes accept unconditionally.']), 0)
        archived = {path: path.read_bytes() for path in run.rglob('*') if path.is_file()}
        candidate.write_text('Repository evidence can evolve after the decision closes.')
        report = run / 'decision.md'
        task = self.add('T-decided', 'src', council_run=report)
        self.assertEqual(task['council'], council_reference(self.root, run.name))
        self.assertIn(council.sha(archived[run / 'candidate-v1.md']), task['council']['candidate_id'])
        self.assertEqual(task['council']['report'], report.relative_to(self.root).as_posix())
        for path, data in archived.items():
            self.assertEqual(path.read_bytes(), data)
        report.write_text('Tampered decision')
        with self.assertRaisesRegex(ValueError, 'report changed'):
            council_reference(self.root, run)
        report.write_bytes(archived[report])
        (run / 'codex-vote.json').write_text('Tampered vote')
        with self.assertRaisesRegex(ValueError, 'artifact changed'):
            council_reference(self.root, run)
        with self.assertRaisesRegex(ValueError, 'current project'):
            council_reference(self.root, self.root / 'other' / 'decisions' / run.name)


if __name__ == '__main__':
    unittest.main()
