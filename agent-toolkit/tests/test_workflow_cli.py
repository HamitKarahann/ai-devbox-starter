import json
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest

CLI = Path(__file__).resolve().parents[1] / 'workflow_cli.py'


class WorkflowCLI(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='workflow cli ')
        self.addCleanup(temp.cleanup)
        self.parent = Path(temp.name).resolve()
        self.root = self.parent / 'project with spaces'
        self.root.mkdir()
        self.source = self.root / 'source file.py'
        self.source.write_text("print('initial')\n")
        (self.root / 'other.py').write_text("print('other')\n")
        self.git('init', '-q')
        self.git('config', 'user.name', 'Workflow fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.git('config', 'commit.gpgsign', 'false')
        self.git('config', 'core.hooksPath', '/dev/null')
        self.commit(self.root, 'Fixture baseline')

    def git(self, *args, cwd=None):
        result = subprocess.run(['git', *args], cwd=cwd or self.root, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def commit(self, cwd, message):
        self.git('add', '-A', cwd=cwd)
        self.git('commit', '-qm', message, cwd=cwd)
        return self.git('rev-parse', 'HEAD', cwd=cwd)

    def cli(self, *args, cwd=None, code=0):
        result = subprocess.run([sys.executable, '-B', str(CLI), *map(str, args)], cwd=cwd or self.root,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, code, f'{args}\n{result.stdout}\n{result.stderr}')
        return result

    def add(self, task='T-12', *, path='source file.py', command=None, depends=None):
        command = command or [sys.executable, '-B', path]
        dependency = [] if depends is None else ['--depends-on', depends]
        self.cli('add', task, '--title', 'Improve the sample feature', '--path', path,
                 '--criterion', 'AC-1=Feature behaves as documented',
                 '--check', 'unit=' + shlex.join(command), *dependency)

    def status(self, task='T-12'):
        return json.loads(self.cli('status', task, '--json').stdout)

    def submit(self, task='T-12'):
        result = self.cli('submit', task).stdout.strip()
        self.assertRegex(result, r'^sha256:[0-9a-f]{64}$')
        return result

    def accept(self, snapshot, task='T-12'):
        self.cli('accept', task, 'AC-1', '--snapshot', snapshot, '--evidence', 'Observed the feature output')

    def approve(self, snapshot, task='T-12', reviewer='claude-reviewer-1', *, code=0):
        return self.cli('review', task, '--reviewer', reviewer, '--verdict', 'approve',
                        '--snapshot', snapshot, code=code)

    def test_task_handoff_execution_and_snapshot_evidence_from_public_cli(self):
        self.assertEqual(json.loads(self.cli('status', '--json').stdout), [])
        self.assertFalse((self.root / '.devbox-workflow').exists())
        self.assertIn('Unknown task', self.cli('submit', 'T-12', code=1).stderr)
        self.add()
        package = self.root / 'subdirectory'
        package.mkdir()
        self.cli('assign', 'T-12', '--owner', 'codex-coder-1', cwd=package)
        handoff = self.cli('handoff', 'T-12').stdout
        self.assertIn('Role: devbox-coder', handoff)
        self.assertIn(f'Working directory: {self.root}', handoff)
        self.assertIn('Owned paths: source file.py', handoff)
        self.assertIn('AC-1: Feature behaves as documented', handoff)
        self.source.write_text("print('feature output verified')\n")
        snapshot = self.submit()
        reviewer = self.cli('handoff', 'T-12', '--for', 'reviewer').stdout
        self.assertIn(f'Review this exact integrated snapshot: {snapshot}', reviewer)
        self.assertIn('independent approval', self.cli('complete', 'T-12', code=1).stderr)
        check = self.cli('check', 'T-12', 'unit')
        self.assertIn('feature output verified', check.stdout)
        self.accept(snapshot)
        self.assertIn('independent reviewer', self.approve(snapshot, reviewer='CODEX-CODER-1', code=1).stderr)
        self.approve(snapshot)
        self.cli('complete', 'T-12')
        self.cli('complete', 'T-12')
        state = self.status()
        self.assertEqual((state['status'], state['completed_snapshot']), ('done', snapshot))
        self.assertEqual(state['acceptance']['AC-1']['snapshot'], snapshot)
        recorded = state['checks']['unit']
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0]['argv'], [sys.executable, '-B', 'source file.py'])
        self.assertEqual((recorded[0]['exit_code'], recorded[0]['snapshot']), (0, snapshot))
        self.assertEqual(state['reviews'][-1]['reviewer'], 'claude-reviewer-1')

    def test_failed_command_and_stale_approval_prevent_completion(self):
        self.add()
        self.cli('assign', 'T-12', '--owner', 'coder')
        self.source.write_text("import sys\nprint('fixture failing diagnostic', file=sys.stderr)\nsys.exit(7)\n")
        old = self.submit()
        self.assertIn('fixture failing diagnostic', self.cli('check', 'T-12', 'unit', code=7).stderr)
        self.accept(old)
        self.approve(old)
        self.assertIn('failed (exit 7)', self.cli('complete', 'T-12', code=1).stderr)
        self.source.write_text("print('fixed')\n")
        self.assertIn('Code changed since submit', self.cli('complete', 'T-12', code=1).stderr)
        self.assertTrue(any('changed since submit' in reason for reason in self.status()['blockers']))
        new = self.submit()
        self.assertNotEqual(new, old)
        self.assertIn('differs from the submitted snapshot', self.approve(old, code=1).stderr)
        self.cli('check', 'T-12', 'unit')
        self.accept(new)
        self.assertIn('independent approval', self.cli('complete', 'T-12', code=1).stderr)
        self.approve(new)
        self.cli('complete', 'T-12')
        state = self.status()
        self.assertEqual([(c['exit_code'], c['snapshot']) for c in state['checks']['unit']], [(7, old), (0, new)])
        self.assertEqual(state['completed_snapshot'], new)

    def test_findings_require_an_independent_resolution(self):
        self.add()
        self.cli('assign', 'T-12', '--owner', 'coder')
        first = self.submit()
        self.cli('review', 'T-12', '--reviewer', 'reviewer', '--snapshot', first,
                 '--verdict', 'changes_requested', '--finding', 'R-1=Required output is missing')
        self.assertEqual(self.status()['status'], 'in_progress')
        self.assertIn('Finding R-1: Required output is missing', self.cli('handoff', 'T-12').stdout)
        self.source.write_text("print('required output')\n")
        fixed = self.submit()
        self.cli('check', 'T-12', 'unit')
        self.accept(fixed)
        self.approve(fixed, reviewer='reviewer')
        self.assertIn("finding 'R-1' is open", self.cli('complete', 'T-12', code=1).stderr)
        cmd = ('resolve', 'T-12', 'R-1', '--snapshot', fixed, '--evidence', 'Observed the exact output')
        self.assertIn('independent reviewer', self.cli(*cmd, '--reviewer', 'coder', code=1).stderr)
        self.cli(*cmd, '--reviewer', 'reviewer')
        self.approve(fixed, reviewer='reviewer')
        self.cli('complete', 'T-12')
        state = self.status()
        history = state['findings']['R-1']['history']
        self.assertEqual([(item['status'], item['snapshot']) for item in history], [('open', first), ('closed', fixed)])
        self.assertEqual(history[-1]['evidence'], 'Observed the exact output')

    def test_worktrees_integrate_independent_scopes_and_revisions(self):
        self.add('T-1')
        self.add('T-2', path='other.py')
        self.add('T-overlap')
        self.add('T-dependent', path='other.py', depends='T-1')
        self.cli('assign', 'T-1', '--owner', 'coder-1')
        self.assertIn('overlapping', self.cli('assign', 'T-overlap', '--owner', 'coder-3', code=1).stderr)
        self.assertIn('waits for T-1', self.cli('assign', 'T-dependent', '--owner', 'coder-3', code=1).stderr)
        self.cli('assign', 'T-2', '--owner', 'coder-2')
        first = self.parent / 'first worktree'
        other = self.parent / 'second worktree'
        self.cli('worktree', 'T-1', '--at', first)
        self.cli('worktree', 'T-2', '--at', other)
        self.assertIn(str(first), self.cli('handoff', 'T-1').stdout)
        self.assertIn('primary checkout', self.cli('status', cwd=first, code=1).stderr)
        (first / self.source.name).write_text("print('first contribution')\n")
        self.commit(first, 'First task contribution')
        (other / 'other.py').write_text("print('second contribution')\n")
        self.commit(other, 'Independent second contribution')
        self.assertIn('Integrate the latest commits', self.cli('submit', 'T-1', code=1).stderr)
        self.cli('integrate', 'T-1')
        original = self.submit('T-1')
        self.cli('integrate', 'T-2')
        self.assertIn('changed since submit', self.cli('complete', 'T-1', code=1).stderr)
        self.cli('revise', 'T-1')
        (first / self.source.name).write_text("print('revised first contribution')\n")
        self.commit(first, 'Revised first contribution')
        self.cli('integrate', 'T-1')
        final = self.submit('T-1')
        self.assertNotEqual(original, final)
        self.assertEqual(self.source.read_text(), "print('revised first contribution')\n")
        self.assertEqual((self.root / 'other.py').read_text(), "print('second contribution')\n")
        self.cli('check', 'T-1', 'unit')
        self.accept(final, 'T-1')
        self.approve(final, 'T-1')
        self.cli('complete', 'T-1')
        self.cli('cancel', 'T-2', '--reason', 'The demo has recorded the integration.')
        self.cli('assign', 'T-dependent', '--owner', 'coder-3')
        self.assertEqual(self.status('T-dependent')['status'], 'in_progress')
        self.assertEqual(self.status('T-2')['worktree']['path'], str(other))

    def test_interrupted_check_requires_an_explicit_retry(self):
        script = """
import os
from pathlib import Path
import signal

marker = Path('.devbox-workflow/fixture-first-check')
if not marker.exists():
    marker.touch()
    os.kill(os.getppid(), signal.SIGKILL)
"""
        self.add(command=[sys.executable, '-B', '-c', script])
        self.cli('assign', 'T-12', '--owner', 'coder')
        snapshot = self.submit()
        self.cli('check', 'T-12', 'unit', code=-signal.SIGKILL)
        self.assertIn('unit', self.status()['pending_checks'])
        self.assertIn('Previous check was interrupted', self.cli('check', 'T-12', 'unit', code=1).stderr)
        self.cli('check', 'T-12', 'unit', '--retry')
        state = self.status()
        self.assertEqual(state['pending_checks'], {})
        self.assertEqual([(c['exit_code'], c['snapshot']) for c in state['checks']['unit']], [(0, snapshot)])

    def test_owner_stays_reserved_while_an_orphaned_check_finishes(self):
        started, release = self.parent / 'started', self.parent / 'release'
        script = ("from pathlib import Path\nimport sys,time\n"
                  "Path(sys.argv[1]).touch()\n"
                  "for _ in range(500):\n"
                  " if Path(sys.argv[2]).exists(): break\n"
                  " time.sleep(.02)\n")
        self.add(command=[sys.executable, '-B', '-c', script, str(started), str(release)])
        self.cli('assign', 'T-12', '--owner', 'worker')
        self.submit()
        with subprocess.Popen([sys.executable, '-B', str(CLI), 'check', 'T-12', 'unit'],
                              cwd=self.root) as proc:
            try:
                for _ in range(250):
                    if started.exists():
                        break
                    time.sleep(.02)
                self.assertTrue(started.exists())
                self.assertIn('already running', self.cli('revise', 'T-12', code=1).stderr)
                proc.kill()
                proc.wait(timeout=5)
                self.assertIn('already running', self.cli('cancel', 'T-12', '--reason', 'superseded', code=1).stderr)
                self.assertEqual(self.status()['status'], 'in_review')
            finally:
                release.touch()
        for _ in range(100):
            cancelled = subprocess.run([sys.executable, '-B', str(CLI), 'cancel', 'T-12', '--reason', 'superseded'],
                                       cwd=self.root, capture_output=True, text=True, timeout=5)
            if cancelled.returncode == 0:
                break
            self.assertIn('already running', cancelled.stderr)
            time.sleep(.02)
        self.assertEqual(self.status()['status'], 'cancelled')


if __name__ == '__main__':
    unittest.main()
