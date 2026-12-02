import contextlib
import io
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch
import sys

TOOL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOL))
import council
import storage


class CouncilWorkflow(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='council project ')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(contextlib.chdir(self.root))
        self.enterContext(patch.object(council, 'probe', side_effect=self.probe))
        self.turns = []
        self.verdicts = {}
        self.invocation = self.enterContext(patch.object(council, 'run_participant', side_effect=self.native))
        Path('brief.md').write_text('Choose a data migration strategy.')
        Path('evidence.txt').write_text('Synthetic acceptance criteria for this decision.')
        Path('candidate.md').write_text('# Backfill in batches\n\nUse checkpoints.\n\n## Next PM task\n\nAssign the migration rehearsal.\n')

    @staticmethod
    def probe(name, *, manual=False):
        return dict(available=True, automatic=True, version=f'{name} fixture version', reason='')

    def vote(self, name, packet, *, verdict='accept', reason='The migration preserves the required data.', blockers=None):
        candidate_id = re.search(r'candidate_id \("([^"]+)"\)', packet)[1]
        return dict(participant=name, candidate_id=candidate_id, verdict=verdict, reason=reason,
                    blocking_objections=blockers if blockers is not None else [])

    def native(self, name, prompt, artifacts, *, before_dispatch=lambda: None):
        before_dispatch()
        artifacts.mkdir()
        number = int(artifacts.name.split('-')[0])
        if number == 3:
            custom = self.verdicts.get(name, {})
            output = custom if isinstance(custom, str) else json.dumps(self.vote(name, prompt, **custom))
        else:
            output = f'Independent content from {name} in round {number}.'
        self.turns.append((name, number, prompt))
        (artifacts / 'stdout').write_text(output)
        (artifacts / 'stderr').write_text('fixture diagnostic')
        return output

    def cmd(self, *args, ok=True):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = council.main(list(args))
        self.assertEqual(result == 0, ok, f'{args}\n{out.getvalue()}\n{err.getvalue()}')
        return out.getvalue(), err.getvalue()

    def start(self, *args, ok=True):
        self.cmd('start', '--brief', 'brief.md', '--evidence', 'evidence.txt', *args, ok=ok)
        return next(Path('decisions').iterdir())

    def state(self, run):
        return json.loads((run / 'state.json').read_bytes())

    def to_vote(self):
        run = self.start()
        self.cmd('review', str(run))
        self.cmd('vote', str(run), '--candidate', 'candidate.md')
        return run

    def test_automatic_rounds_real_artifacts_and_confirmation(self):
        run = self.to_vote()
        self.assertEqual(self.state(run)['status'], 'awaiting_confirmation')
        self.assertEqual(len(self.turns), 6)
        for name, number, prompt in self.turns:
            self.assertIn('Synthetic acceptance criteria', prompt)
            peer = 'claude' if name == 'codex' else 'codex'
            if number == 1:
                self.assertNotIn('Independent content from', prompt)
            if number >= 2:
                self.assertIn(f'Independent content from {peer} in round 1.', prompt)
            if number == 3:
                self.assertIn(council.sha(Path('candidate.md').read_bytes()), prompt)
            self.assertTrue((run / 'calls' / f'{number}-{name}' / 'stderr').is_file())
        self.cmd('review', str(run), ok=False)
        self.cmd('finalize', run.name, '--verdict', 'agreed', '--reason', 'Reviewed both unconditional reasons.')
        self.assertEqual(self.state(run)['status'], 'agreed')
        decision = (run / 'decision.md').read_text()
        for text in ('Backfill in batches', 'Assign the migration rehearsal.', 'evidence.txt', 'codex', 'claude',
                     'The migration preserves the required data.'):
            self.assertIn(text, decision)
        self.cmd('vote', str(run), '--candidate', 'candidate.md', ok=False)
        self.assertEqual(len(self.turns), 6)

    def test_conditional_reason_is_escalated_by_coordinator(self):
        self.verdicts['claude'] = dict(reason='I accept provided the owner adds a rollback rehearsal.')
        run = self.to_vote()
        self.cmd('finalize', str(run), '--verdict', 'needs_user_decision', '--reason', 'Claude conditions acceptance on another rehearsal.')
        self.assertEqual(self.state(run)['status'], 'needs_user_decision')
        self.assertIn('provided the owner', (run / 'decision.md').read_text())

    def test_explicit_objection_cannot_be_overridden(self):
        self.verdicts['claude'] = dict(blockers=['No rollback exercise.'])
        run = self.to_vote()
        self.assertEqual(self.state(run)['status'], 'needs_user_decision')
        self.cmd('finalize', str(run), '--verdict', 'agreed', '--reason', 'override', ok=False)
        self.assertIn('No rollback exercise.', (run / 'decision.md').read_text())

    def test_invalid_vote_blocks_without_new_calls(self):
        self.verdicts['codex'] = '{"stale_response": true}'
        run = self.start()
        self.cmd('review', str(run))
        self.cmd('vote', str(run), '--candidate', 'candidate.md', ok=False)
        self.assertEqual(self.state(run)['status'], 'blocked')
        self.assertEqual((run / 'replies/3-codex.txt').read_text(), self.verdicts['codex'])
        self.assertFalse((run / 'codex-vote.json').exists())
        self.cmd('review', str(run), ok=False)
        self.assertEqual(len(self.turns), 5)

    def fenced_last_vote(self, *, legacy=False, **fields):
        run = self.start()
        self.cmd('review', str(run))
        parse = council.parse_vote

        def participant(name, packet, *args, **kwargs):
            if name == 'claude':
                self.verdicts[name] = '```json\n' + json.dumps(self.vote(name, packet, **fields)) + '\n```'
            return self.native(name, packet, *args, **kwargs)

        def old_parser(text, name, candidate_id):
            if legacy and text.startswith('```'):
                raise council.RunError(f'Invalid JSON vote from {name}: Expecting value: line 1 column 1 (char 0)')
            return parse(text, name, candidate_id)

        with patch.object(council, 'run_participant', side_effect=participant), patch.object(council, 'parse_vote', old_parser):
            self.cmd('vote', str(run), '--candidate', 'candidate.md', ok=not legacy)
        return run

    def test_fenced_final_vote_preserves_raw_and_objections(self):
        run = self.fenced_last_vote(blockers=['A rollback rehearsal is missing.'])
        self.assertEqual(self.state(run)['status'], 'needs_user_decision')
        self.assertEqual((run / 'replies/3-claude.txt').read_text(), self.verdicts['claude'])
        self.assertEqual(json.loads((run / 'claude-vote.json').read_bytes())['blocking_objections'],
                         ['A rollback rehearsal is missing.'])

    def test_vote_accepts_only_one_complete_object_with_a_matching_identity(self):
        fields = dict(participant='claude', candidate_id='this-run', verdict='object', reason='Open risk.',
                      blocking_objections=['Open risk.'])
        vote = json.dumps(fields)
        for opening in ('```', '```json', '```JSON'):
            self.assertEqual(council.parse_vote(f'  {opening}\r\n{vote}\r\n```\n', 'claude', 'this-run'), fields)
        block = '```json\n' + vote + '\n```'
        for invalid in ('Please accept:\n' + block, block + '\nOnly if we add a test.', block + '\n' + block,
                        '```python\n' + vote + '\n```', block.replace('this-run', 'another-run'),
                        block.replace('claude', 'codex'), block.replace('"object"', '"accept", "verdict": "object"')):
            with self.subTest(invalid=invalid), self.assertRaises(council.RunError):
                council.parse_vote(invalid, 'claude', 'this-run')

    def test_recheck_legacy_fenced_vote_is_local_idempotent_and_requires_confirmation(self):
        run = self.fenced_last_vote(legacy=True)
        state = self.state(run)
        self.assertEqual(state['status'], 'blocked')
        inputs = {p: (run / p).read_bytes() for p in set(state['artifacts']) - {'decision.md'}}
        diagnostics = {p: (run / p).read_bytes() for p in state['transport_files']}
        with patch.object(council, 'probe', side_effect=AssertionError('unexpected probe')), \
                patch.object(council, 'run_participant', side_effect=AssertionError('unexpected dispatch')):
            self.cmd('recheck-vote', str(run))
            recovered = self.state(run)
            self.assertEqual(recovered['status'], 'awaiting_confirmation')
            self.assertEqual(recovered['used'], state['used'])
            self.assertEqual(recovered['rechecked_vote'], {'call': '3-claude', 'previous_reason': state['reason']})
            self.assertEqual(recovered['calls']['3-claude']['phase'], 'done')
            self.cmd('recheck-vote', str(run))
            self.assertEqual(self.state(run), recovered)
            self.cmd('finalize', str(run), '--verdict', 'agreed', '--reason', 'Checked both unconditional reasons.')
            Path('evidence.txt').write_text('A later project revision.')
            self.cmd('recheck-vote', str(run))
            self.assertEqual(self.state(run)['status'], 'agreed')
        for path, data in (inputs | diagnostics).items():
            self.assertEqual((run / path).read_bytes(), data)

    def test_recheck_refuses_changed_evidence_and_retry_preserves_unowned_files(self):
        run = self.fenced_last_vote(legacy=True)
        journal = (run / 'state.json').read_bytes()
        for path in (Path('evidence.txt'), run / 'candidate-v1.md', run / 'replies/3-claude.txt',
                     run / 'calls/3-claude/stdout', run / 'decision.md'):
            original = path.read_bytes()
            path.write_bytes(b'Changed.')
            self.cmd('recheck-vote', str(run), ok=False)
            self.assertEqual((run / 'state.json').read_bytes(), journal)
            self.assertFalse((run / 'claude-vote.json').exists())
            path.write_bytes(original)

        target = run / 'claude-vote.json'
        target.write_text('Keep this draft.')
        self.cmd('recheck-vote', str(run), ok=False)
        self.assertEqual(target.read_text(), 'Keep this draft.')
        target.unlink()
        with patch.object(council.Council, 'complete_round', side_effect=OSError('interrupted before journal save')):
            self.cmd('recheck-vote', str(run), ok=False)
        self.assertEqual((run / 'state.json').read_bytes(), journal)
        self.assertTrue(target.is_file())
        self.cmd('recheck-vote', str(run))
        self.assertEqual(self.state(run)['status'], 'awaiting_confirmation')

    def test_recheck_does_not_reopen_other_blockers_or_ignore_external_commentary(self):
        run = self.fenced_last_vote(legacy=True)
        original = self.state(run)
        journal = run / 'state.json'
        state = {**original, 'reason': 'Model call timed out'}
        journal.write_bytes(council.json_bytes(state))
        self.cmd('recheck-vote', str(run), ok=False)
        self.assertEqual(self.state(run), state)
        # Model returned valid-looking JSON followed by a condition: the old
        # JSON error matches, but the whole response cannot count as a vote.
        raw = original['calls']['3-claude']['raw']
        extra = (run / raw).read_bytes() + b'\nOnly if the owner adds a rollback rehearsal.'
        (run / raw).write_bytes(extra)
        original['artifacts'][raw] = council.sha(extra)
        journal.write_bytes(council.json_bytes(original))
        self.cmd('recheck-vote', str(run), ok=False)
        self.assertEqual(self.state(run), original)
        self.assertFalse((run / 'claude-vote.json').exists())

    def test_fresh_vote_from_another_council_cannot_be_relayed_even_for_identical_text(self):
        first = self.to_vote()
        foreign = (first / 'claude-vote.json').read_bytes()
        for candidate in ('candidate.md', 'different.md'):
            with self.subTest(candidate=candidate):
                Path('different.md').write_text('Use the alternative design.')
                out, _ = self.cmd('start', '--brief', 'brief.md', '--manual', 'claude')
                run = Path(out.split('  ')[0])
                for stage in (1, 2):
                    if stage == 2:
                        self.cmd('review', str(run))
                    self.cmd('packet', str(run), 'claude')
                    Path('reply.txt').write_text(f'Independent answer for round {stage}')
                    self.cmd('reply', str(run), 'claude', '--file', 'reply.txt')
                self.cmd('vote', str(run), '--candidate', candidate)
                packet, _ = self.cmd('packet', str(run), 'claude')
                expected = self.vote('claude', packet)['candidate_id']
                self.assertIn(council.sha(Path(candidate).read_bytes()), expected)
                self.assertNotEqual(expected, json.loads(foreign)['candidate_id'])
                Path('relay.json').write_bytes(foreign)
                self.cmd('reply', str(run), 'claude', '--file', 'relay.json', ok=False)
                self.assertEqual(self.state(run)['status'], 'blocked')
                self.assertFalse((run / 'claude-vote.json').exists())

    def test_invalid_candidate_path_preserves_completed_rounds_for_retry(self):
        run = self.start()
        self.cmd('review', str(run))
        before = (run / 'state.json').read_bytes()
        Path('binary').write_bytes(b'\xff')
        Path('blank').write_bytes(b'\n')
        for invalid in ('missing-file.md', 'binary', 'blank', '.'):
            _, err = self.cmd('vote', str(run), '--candidate', invalid, ok=False)
            self.assertIn('--candidate', err)
            self.assertEqual((run / 'state.json').read_bytes(), before)
            self.assertFalse((run / 'candidate-v1.md').exists())
        self.assertEqual(len(self.turns), 4)
        self.cmd('vote', str(run), '--candidate', 'candidate.md')
        self.assertEqual(self.state(run)['status'], 'awaiting_confirmation')
        self.assertEqual(self.state(run)['used'], 6)

    def test_report_conflict_after_candidate_freeze_allows_same_vote_to_retry(self):
        run = self.start()
        self.cmd('review', str(run))
        report = run / 'decision.md'
        reserve = council.Council.reserve_report

        def editor_saves(instance):
            report.write_text('Keep my draft.')
            reserve(instance)

        with patch.object(council.Council, 'reserve_report', editor_saves):
            self.cmd('vote', str(run), '--candidate', 'candidate.md', ok=False)
        self.assertEqual(self.state(run)['used'], 4)
        self.assertEqual(self.state(run)['status'], 'ready_for_vote')
        frozen = run / 'candidate-v1.md'
        self.assertEqual(frozen.read_bytes(), Path('candidate.md').read_bytes())
        self.assertEqual(report.read_text(), 'Keep my draft.')
        report.rename(run / 'notes.md')
        Path('other.md').write_text('A different proposed decision.')
        _, message = self.cmd('vote', str(run), '--candidate', 'other.md', ok=False)
        self.assertIn('Keep it in place', message)
        self.assertIn('candidate.md', message)
        self.assertEqual(self.state(run)['used'], 4)
        self.assertEqual(frozen.read_bytes(), Path('candidate.md').read_bytes())
        self.cmd('vote', str(run), '--candidate', 'candidate.md')
        self.assertEqual(self.state(run)['status'], 'awaiting_confirmation')
        self.assertEqual(self.state(run)['used'], 6)
        self.assertEqual((run / 'notes.md').read_text(), 'Keep my draft.')

    def test_unjournaled_matching_candidate_is_reused_without_replacement(self):
        run = self.start()
        self.cmd('review', str(run))
        frozen = run / 'candidate-v1.md'
        frozen.write_bytes(Path('candidate.md').read_bytes())
        published = frozen.stat()
        self.cmd('vote', str(run), '--candidate', 'candidate.md')
        self.assertTrue(os.path.samestat(frozen.stat(), published))
        self.assertEqual(self.state(run)['used'], 6)
        self.assertEqual(self.state(run)['inputs']['candidate-v1.md'], 'candidate.md')

    def test_drift_during_vote_blocks_without_reusing_response(self):
        run = self.start()
        self.cmd('review', str(run))
        def change(name, prompt, artifacts, *, before_dispatch):
            before_dispatch()
            Path('candidate.md').write_text('A different migration strategy.')
            return self.native(name, prompt, artifacts)
        self.invocation.side_effect = change
        self.cmd('vote', str(run), '--candidate', 'candidate.md', ok=False)
        self.assertIn('Project input changed', (run / 'decision.md').read_text())
        self.assertFalse((run / 'codex-vote.json').exists())
        self.assertTrue((run / 'replies/3-codex.txt').exists())
        self.assertEqual(self.state(run)['used'], 5)

    def test_changed_participant_vote_prevents_finalization(self):
        run = self.to_vote()
        path = run / 'claude-vote.json'
        path.write_text(json.dumps(json.loads(path.read_bytes()) | {'reason': 'Changed after capture.'}))
        self.cmd('finalize', str(run), '--verdict', 'agreed', '--reason', 'Done.', ok=False)
        self.assertEqual(self.state(run)['status'], 'blocked')
        self.assertIn('artifact changed', (run / 'decision.md').read_text())

    def test_closed_decision_survives_live_edits_but_detects_changed_archive(self):
        run = self.to_vote()
        self.cmd('finalize', str(run), '--verdict', 'agreed', '--reason', 'Both reasons accept the migration.')
        original = (run / 'decision.md').read_bytes()
        Path('evidence.txt').unlink()
        Path('candidate.md').write_text('New project work after the council closed.')
        out, _ = self.cmd('status', str(run))
        self.assertIn('agreed', out)
        self.assertEqual((run / 'decision.md').read_bytes(), original)
        self.assertIn(b'Plan validation', original)
        (run / 'evidence/01-evidence.txt').write_text('Changed archive.')
        self.cmd('status', str(run), ok=False)
        self.assertEqual(self.state(run)['status'], 'blocked')
        self.assertIn('Council artifact changed', (run / 'decision.md').read_text())

    def test_missing_closed_report_with_legacy_oversized_brief_can_be_restored(self):
        brief = b'Historical brief.\n' + b'x' * council.MAX_INPUT_BYTES
        Path('brief.md').write_bytes(brief)
        # Publish and hash the complete archive under the former input allowance.
        with patch.object(council, 'MAX_INPUT_BYTES', len(brief)):
            run = self.to_vote()
            self.cmd('finalize', str(run), '--verdict', 'agreed', '--reason', 'Both accept.')
        report = run / 'decision.md'
        saved = report.rename(run / 'original.md')
        journal = (run / 'state.json').read_bytes()
        self.assertIn(brief, saved.read_bytes())
        _, err = self.cmd('status', str(run), ok=False)
        self.assertIn('brief.md', err)
        self.assertIn('Restore the original decision.md', err)
        self.assertFalse(report.exists())
        self.assertEqual((run / 'state.json').read_bytes(), journal)
        saved.rename(report)
        self.cmd('status', str(run))
        self.assertEqual((run / 'state.json').read_bytes(), journal)
        self.assertEqual(self.state(run)['artifacts']['decision.md'], council.sha(report.read_bytes()))

    def test_live_drift_during_final_report_publication_blocks_agreement(self):
        run = self.to_vote()
        write = council.atomic
        def publish(path, data, *args, **kwargs):
            write(path, data, *args, **kwargs)
            if path == run.resolve() / 'decision.md' and b'**Status** agreed' in data:
                Path('evidence.txt').write_text('Changed during final publication.')
        with patch.object(council, 'atomic', publish):
            self.cmd('finalize', str(run), '--verdict', 'agreed', '--reason', 'Both accepted.', ok=False)
        self.assertEqual(self.state(run)['status'], 'blocked')
        self.assertIn('Project input changed', (run / 'decision.md').read_text())

    def test_draft_at_report_path_can_be_renamed_before_voting_or_finalizing(self):
        run = self.start()
        self.cmd('review', str(run))
        report = run / 'decision.md'
        alias = self.root / 'candidate-alias'
        os.link(report, alias)
        _, err = self.cmd('vote', str(run), '--candidate', str(alias), ok=False)
        self.assertIn('reserved', err)
        report.write_text('My candidate draft.')
        _, err = self.cmd('vote', str(run), '--candidate', str(report), ok=False)
        self.assertIn('Move', err)
        self.assertEqual(self.state(run)['status'], 'ready_for_vote')
        self.assertEqual(len(self.turns), 4)
        self.assertEqual(report.read_text(), 'My candidate draft.')
        draft = run / 'draft.md'
        report.rename(draft)
        self.cmd('vote', str(run), '--candidate', str(draft))
        self.assertEqual((run / 'candidate-v1.md').read_text(), 'My candidate draft.')
        report.write_text('My annotations on the vote.')
        self.cmd('finalize', str(run), '--verdict', 'agreed', '--reason', 'All accept.', ok=False)
        self.assertEqual(self.state(run)['status'], 'awaiting_confirmation')
        self.assertEqual(report.read_text(), 'My annotations on the vote.')
        report.rename(run / 'notes.md')
        self.cmd('finalize', str(run), '--verdict', 'agreed', '--reason', 'All accept.')
        self.assertEqual(len(self.turns), 6)
        self.assertEqual(self.state(run)['status'], 'agreed')

    def test_brief_and_evidence_cannot_alias_reserved_report(self):
        snapshot = council.Council.snapshot
        for flag in ('--brief', '--evidence'):
            with self.subTest(flag=flag):
                supplied = f'{flag[2:]}-linked.txt'
                def prepare_alias(instance, source, name, **kwargs):
                    if source == supplied:
                        report = instance.path / 'decision.md'
                        report.write_text('Original project input.')
                        (self.root / supplied).symlink_to(report)
                    return snapshot(instance, source, name, **kwargs)
                args = [] if flag == '--brief' else ['--brief', 'brief.md']
                with patch.object(council.Council, 'snapshot', prepare_alias):
                    _, err = self.cmd('start', *args, flag, supplied, ok=False)
                self.assertIn('reserved', err)
                self.assertEqual(Path(supplied).read_text(), 'Original project input.')
                self.assertEqual(self.turns, [])

    def test_manual_collision_preserves_blocker_and_original_file(self):
        run = self.start('--manual', 'all')
        report = run / 'decision.md'
        report.write_text('Coordinator notes.')
        self.cmd('packet', str(run), 'claude', ok=False)
        self.assertEqual(self.state(run)['used'], 0)
        kept = run / 'notes.md'
        report.rename(kept)
        self.cmd('packet', str(run), 'claude')
        self.assertEqual(self.state(run)['used'], 1)
        report.write_text('More coordinator notes.')
        _, err = self.cmd('block', str(run), '--reason', 'Native authentication failed.', ok=False)
        self.assertIn('Native authentication failed', err)
        self.assertIn('Move', err)
        self.assertEqual(self.state(run)['status'], 'blocked')
        self.assertEqual(report.read_text(), 'More coordinator notes.')
        report.rename(run / 'later-notes.md')
        self.cmd('status', str(run), ok=False)
        self.assertIn('Native authentication failed', report.read_text())
        self.assertEqual(kept.read_text(), 'Coordinator notes.')

    def test_report_conflict_during_voting_reuses_completed_votes_after_restoration(self):
        run = self.start()
        self.cmd('review', str(run))
        report = run / 'decision.md'
        def add_notes(name, prompt, artifacts, *, before_dispatch):
            before_dispatch()
            if name == 'claude':
                report.write_text('Private draft saved during the call.')
            return self.native(name, prompt, artifacts)
        self.invocation.side_effect = add_notes
        self.cmd('vote', str(run), '--candidate', 'candidate.md', ok=False)
        self.assertEqual(report.read_text(), 'Private draft saved during the call.')
        self.assertEqual(self.state(run)['used'], 6)
        report.rename(run / 'private.md')
        self.cmd('finalize', str(run), '--verdict', 'agreed', '--reason', 'Both accept.')
        self.assertEqual(len(self.turns), 6)
        self.assertIn('**Status** agreed', report.read_text())

    def test_updated_cli_before_vote_does_not_spend_its_call(self):
        run = self.start()
        self.cmd('review', str(run))
        def updated(name, *, manual=False):
            info = self.probe(name)
            if name == 'claude':
                info['version'] = 'new-release'
            return info
        with patch.object(council, 'probe', side_effect=updated):
            self.cmd('vote', str(run), '--candidate', 'candidate.md', ok=False)
        state = self.state(run)
        self.assertEqual(state['status'], 'blocked')
        self.assertEqual(state['used'], 4)
        self.assertEqual(state['calls']['3-claude']['phase'], 'pending')
        self.assertFalse((run / 'calls/3-claude').exists())
        self.assertIn('changed before the turn', state['reason'])
        self.assertEqual(len(self.turns), 4)

    def test_loss_of_automatic_capability_blocks_before_reservation(self):
        run = self.start()
        def unavailable(name, **kwargs):
            return self.probe(name) | dict(automatic=False, reason='capability missing')
        with patch.object(council, 'probe', side_effect=unavailable):
            self.cmd('review', str(run), ok=False)
        self.assertEqual(self.state(run)['used'], 2)
        self.assertIn('capability missing', self.state(run)['reason'])
        self.assertFalse((run / 'calls/2-codex').exists())
        self.assertEqual(len(self.turns), 2)

    def test_editor_wins_race_after_create_only_absence_check(self):
        # Interleave an editor exactly after the final absence check, before
        # the kernel publishes the staged decision. Exercise the actual CLI.
        check = storage.check_version
        def concurrent_create(path, expected):
            check(path, expected)
            if expected is None and path.name == 'decision.md':
                with path.open('x') as editor:
                    editor.write('My draft')
        with patch.object(storage, 'check_version', concurrent_create):
            run = self.start(ok=False)
        self.assertEqual((run / 'decision.md').read_text(), 'My draft')
        self.assertEqual(self.state(run)['used'], 0)
        self.assertEqual(self.turns, [])

    def test_changed_raw_transport_prevents_finalization(self):
        run = self.to_vote()
        (run / 'calls/3-claude/stdout').write_bytes(b'replaced transport record')
        self.cmd('finalize', str(run), '--verdict', 'agreed', '--reason', 'Done.', ok=False)
        self.assertIn('Participant transport record changed', (run / 'decision.md').read_text())

    def test_transport_preparation_failure_after_discovery_costs_no_call(self):
        self.invocation.side_effect = ValueError('private session storage became unavailable')
        run = self.start(ok=False)
        self.assertEqual(self.state(run)['used'], 0)
        self.assertEqual(self.state(run)['calls']['1-codex']['phase'], 'pending')
        self.assertIn('private session storage', (run / 'decision.md').read_text())
        self.assertEqual(self.turns, [])

    def test_transport_failure_preserves_diagnostics_and_stops_remaining_calls(self):
        def fail(name, prompt, artifacts, *, before_dispatch):
            before_dispatch()
            artifacts.mkdir()
            (artifacts / 'stdout').write_bytes(b'')
            (artifacts / 'stderr').write_text('fixture login required')
            raise ValueError('not authenticated')
        self.invocation.side_effect = fail
        run = self.start(ok=False)
        self.assertEqual(self.state(run)['used'], 1)
        self.assertIn('calls/1-codex', (run / 'decision.md').read_text())
        self.assertEqual((run / 'calls/1-codex/stderr').read_text(), 'fixture login required')
        self.assertFalse((run / 'codex-round-1.md').exists())

    def test_all_nine_require_explicit_budget(self):
        names = ','.join(council.PARTICIPANTS)
        self.cmd('start', '--brief', 'brief.md', '--participants', names, ok=False)
        self.assertFalse(Path('decisions').exists())
        run = self.start('--participants', 'all', '--max-calls', '27')
        self.cmd('review', str(run))
        self.cmd('vote', str(run), '--candidate', 'candidate.md')
        self.assertEqual(self.state(run)['used'], 27)
        self.assertEqual(len(list(run.glob('*-vote.json'))), 9)

    def test_mixed_manual_and_automatic_rounds_and_fresh_packets(self):
        run = self.start('--manual', 'claude')
        for number in (1, 2, 3):
            if number == 2:
                self.cmd('review', str(run))
            if number == 3:
                self.cmd('vote', str(run), '--candidate', 'candidate.md')
            self.assertIn(f'packet {run.name} claude', self.cmd('status', str(run))[0])
            self.cmd('reply', str(run), 'claude', '--file', 'reply.txt', ok=False)
            packet, guard = self.cmd('packet', str(run), 'claude')
            self.assertIn(f'round {number} of 3', packet)
            self.assertIn('authentication', guard)
            self.assertIn(f'reply {run.name} claude --file FILE', self.cmd('status', str(run))[0])
            self.cmd('packet', str(run), 'claude', ok=False)
            Path('reply.txt').write_text(json.dumps(self.vote('claude', packet)) if number == 3 else f'Manual review {number}.')
            self.cmd('reply', str(run), 'claude', '--file', 'reply.txt')
        self.assertEqual(self.state(run)['used'], 6)
        self.assertEqual(self.state(run)['status'], 'awaiting_confirmation')
        self.assertTrue(all(name == 'codex' for name, _, _ in self.turns))

    def test_reply_path_errors_preserve_the_issued_packet_for_retry(self):
        run = self.start('--manual', 'claude')
        self.cmd('packet', str(run), 'claude')
        before = (run / 'state.json').read_bytes()
        Path('utf16-reply.md').write_text('Fresh participant response.', encoding='utf-16')
        for path in ('misspelled.md', '.', 'utf16-reply.md'):
            _, error = self.cmd('reply', str(run), 'claude', '--file', path, ok=False)
            self.assertIn('--file', error)
            self.assertEqual((run / 'state.json').read_bytes(), before)
        Path('response.md').write_text('Fresh participant response.')
        original = council.read_project_file

        def deny_response(root, supplied):
            if supplied == 'response.md':
                raise PermissionError('unreadable response')
            return original(root, supplied)

        with patch.object(council, 'read_project_file', side_effect=deny_response):
            _, error = self.cmd('reply', str(run), 'claude', '--file', 'response.md', ok=False)
        self.assertIn('--file', error)
        self.assertEqual((run / 'state.json').read_bytes(), before)
        self.assertFalse((run / 'replies/1-claude.txt').exists())
        self.cmd('reply', str(run), 'claude', '--file', 'response.md')
        self.assertEqual(self.state(run)['status'], 'ready_for_review')
        self.assertEqual(self.state(run)['used'], json.loads(before)['used'])

    def test_manual_reply_rejects_concurrent_replace_and_in_place_edit(self):
        run = self.start('--manual', 'claude')
        self.cmd('packet', str(run), 'claude')
        journal = (run / 'state.json').read_bytes()
        reply = Path('reply.md')
        original_fstat = os.fstat
        for operation in ('replace', 'rewrite'):
            reply.write_text('An older reply.')
            os.utime(reply, ns=(1, 1))
            original = reply.stat()
            edited = False

            def edit_when_open(fd):
                nonlocal edited
                info = original_fstat(fd)
                if not edited and os.path.samestat(original, info):
                    edited = True
                    if operation == 'replace':
                        Path('saved.md').write_text('Fresh answer.')
                        Path('saved.md').replace(reply)
                    else:
                        reply.write_text('Fresh answer.')
                return info

            with self.subTest(operation=operation), patch.object(os, 'fstat', edit_when_open):
                self.cmd('reply', str(run), 'claude', '--file', str(reply), ok=False)
                self.assertTrue(edited)
                self.assertEqual((run / 'state.json').read_bytes(), journal)
                self.assertFalse((run / 'claude-round-1.md').exists())
        self.cmd('reply', str(run), 'claude', '--file', str(reply))
        self.assertEqual((run / 'claude-round-1.md').read_text(), 'Fresh answer.')

    def test_manual_reply_rejects_file_written_before_packet(self):
        run = self.start('--manual', 'claude')
        Path('old.txt').write_text('An earlier reply.')
        os.utime('old.txt', ns=(1, 1))
        self.cmd('packet', str(run), 'claude')
        self.cmd('reply', str(run), 'claude', '--file', 'old.txt', ok=False)
        self.assertEqual(self.state(run)['status'], 'blocked')
        self.assertIn('predates the issued packet', (run / 'decision.md').read_text())
        self.assertFalse((run / 'claude-round-1.md').exists())

    def test_issued_manual_packet_remains_open_after_former_deadline(self):
        run = self.start('--manual', 'claude')
        issued_ns = council.time.time_ns() - 3600 * 10**9
        with patch.object(council.time, 'time_ns', return_value=issued_ns):
            _, instructions = self.cmd('packet', str(run), 'claude')
        self.assertIn('Submit its unedited reply.', instructions)
        self.assertNotIn('180 seconds', instructions)
        state = self.state(run)
        self.assertEqual(state['calls']['1-claude']['issued_ns'], issued_ns)

        status, _ = self.cmd('status', str(run))
        self.assertIn(f'reply {run.name} claude --file FILE', status)
        _, error = self.cmd('reply', str(run), 'claude', '--file', 'missing.md', ok=False)
        self.assertIn('Correct --file and retry.', error)
        self.assertEqual(self.state(run), state)

        Path('late-reply.md').write_text('A fresh response after an hour.')
        self.cmd('reply', str(run), 'claude', '--file', 'late-reply.md')
        self.assertEqual(self.state(run)['status'], 'ready_for_review')
        self.assertEqual(self.state(run)['used'], state['used'])
        self.assertEqual((run / 'claude-round-1.md').read_text(), 'A fresh response after an hour.')

    def test_missing_installation_blocks_manual_and_does_not_substitute(self):
        with patch.object(council, 'probe', return_value=dict(available=False, version=None, automatic=False, reason='missing')):
            run = self.start('--manual', 'codex,claude', ok=False)
        self.assertEqual(self.state(run)['used'], 0)
        self.assertIn('unavailable', (run / 'decision.md').read_text())
        self.assertEqual(self.turns, [])

    def test_reserved_call_after_interruption_cannot_be_repeated(self):
        run = self.start('--manual', 'claude')
        state = self.state(run)
        state['in_flight'] = '1-codex'
        (run / 'state.json').write_bytes(council.json_bytes(state))
        self.cmd('status', str(run), ok=False)
        self.assertIn('Interrupted', (run / 'decision.md').read_text())
        self.assertEqual(len(self.turns), 1)

    def test_locked_run_does_not_consume_another_call(self):
        run = self.start()
        with council.lock_run(run.resolve()):
            self.cmd('review', str(run), ok=False)
        self.assertEqual(self.state(run)['used'], 2)
        self.cmd('review', str(run))
        self.assertEqual(self.state(run)['used'], 4)

    def test_manual_block_keeps_actual_reason(self):
        run = self.start('--manual', 'claude')
        self.cmd('block', str(run), '--reason', 'Native session could not authenticate.', ok=False)
        self.assertEqual(self.state(run)['status'], 'blocked')
        self.assertIn('Native session could not authenticate.', (run / 'decision.md').read_text())

    def test_foreign_manual_artifact_and_preexisting_transport_are_never_reused(self):
        run = self.start('--manual', 'claude')
        self.cmd('packet', str(run), 'claude')
        other = Path('decisions/older')
        other.mkdir()
        stale = other / 'claude-round-1.md'
        stale.write_text('Earlier native response.')
        self.cmd('reply', str(run), 'claude', '--file', str(stale), ok=False)
        self.assertFalse((run / 'claude-round-1.md').exists())

        out, _ = self.cmd('start', '--brief', 'brief.md')
        run = Path(out.split('  ')[0])
        path = run / 'calls/2-codex'
        path.mkdir()
        (path / 'stdout').write_text('Output from a previous invocation.')
        self.cmd('review', str(run), ok=False)
        self.assertEqual(self.state(run)['used'], 2)
        self.assertFalse((run / 'codex-round-2.md').exists())

    def test_evidence_outside_project_is_blocked_before_dispatch(self):
        with tempfile.NamedTemporaryFile() as external:
            out, _ = self.cmd('start', '--brief', 'brief.md', '--evidence', external.name, ok=False)
        run = Path(out.split('  ')[0])
        self.assertIn('inside', (run / 'decision.md').read_text())
        self.assertEqual(self.turns, [])

    def test_oversized_input_is_named_before_snapshot_or_dispatch(self):
        huge = Path('large.log')
        with huge.open('wb') as stream:
            stream.truncate(64 * 1024 * 1024)
        for flag in ('--brief', '--evidence'):
            args = ['--brief', 'brief.md'] if flag == '--evidence' else []
            out, err = self.cmd('start', *args, flag, str(huge), ok=False)
            run = Path(out.split('  ')[0])
            self.assertIn('large.log exceeds', err)
            self.assertNotIn(str(huge), self.state(run)['inputs'].values())
            self.assertEqual(list((run / 'packets').iterdir()), [])
            self.assertEqual(self.state(run)['used'], 0)

    def test_combined_evidence_counts_json_escaping_before_copying(self):
        for name in ('first.txt', 'second.txt'):
            Path(name).write_bytes(b'\x01' * (24 * 1024))
        out, err = self.cmd('start', '--brief', 'brief.md', '--evidence', 'first.txt', 'second.txt',
                            'missing-later.txt', ok=False)
        run = Path(out.split('  ')[0])
        self.assertIn('encoded bytes', err)
        self.assertIn('second.txt', err)
        self.assertFalse((run / 'evidence/02-second.txt').exists())
        self.assertEqual(list((run / 'packets').iterdir()), [])
        self.assertEqual(self.turns, [])

    def test_packet_limit_includes_longest_participant_header_and_json_framing(self):
        args = ('start', '--brief', 'brief.md', '--participants', 'kilo,opencode', '--manual', 'all')
        out, _ = self.cmd(*args)
        first = Path(out.split('  ')[0])
        limit = (first / 'packets/1-opencode.txt').stat().st_size
        self.assertLess((first / 'packets/1-kilo.txt').stat().st_size, limit)
        with patch.object(council, 'MAX_PACKET_BYTES', limit):
            out, _ = self.cmd(*args)
            self.assertEqual((Path(out.split('  ')[0]) / 'packets/1-opencode.txt').stat().st_size, limit)
        with patch.object(council, 'MAX_PACKET_BYTES', limit - 1):
            out, err = self.cmd(*args, ok=False)
        run = Path(out.split('  ')[0])
        self.assertIn('brief.md', err)
        self.assertEqual(list((run / 'packets').iterdir()), [])
        self.assertEqual(self.state(run)['used'], 0)

    def test_live_inputs_are_bounded_on_growth_and_closed_archives_remain_verifiable(self):
        run = self.to_vote()
        Path('evidence.txt').write_bytes(b'x' * (council.MAX_INPUT_BYTES + 1))
        _, err = self.cmd('finalize', str(run), '--verdict', 'agreed', '--reason', 'Both accept.', ok=False)
        self.assertIn('evidence.txt exceeds', err)
        self.assertEqual(self.state(run)['used'], 6)

        Path('evidence.txt').write_text('Short evidence.')
        out, _ = self.cmd('start', '--brief', 'brief.md')
        closed = Path(out.split('  ')[0])
        self.cmd('review', str(closed))
        self.cmd('vote', str(closed), '--candidate', 'candidate.md')
        self.cmd('finalize', str(closed), '--verdict', 'agreed', '--reason', 'Verified.')
        report = (closed / 'decision.md').read_bytes()
        with patch.object(council, 'MAX_INPUT_BYTES', 1), patch.object(council, 'MAX_PACKET_BYTES', 1):
            self.cmd('status', str(closed))
        self.assertEqual((closed / 'decision.md').read_bytes(), report)

    def test_individual_automatic_reply_and_combined_peer_replies_are_bounded(self):
        def decoded(*args, **kwargs):
            self.native(*args, **kwargs)
            return answer
        self.invocation.side_effect = decoded
        answer = '🙂' * (council.MAX_INPUT_BYTES // 4 + 1)
        run = self.start(ok=False)
        self.assertEqual(self.state(run)['used'], 1)
        self.assertIn('codex reply', self.state(run)['reason'])
        self.assertTrue((run / 'calls/1-codex/stdout').is_file())
        self.assertFalse((run / 'replies/1-codex.txt').exists())

        answer = '\x01' * (24 * 1024)
        out, _ = self.cmd('start', '--brief', 'brief.md')
        run = Path(out.split('  ')[0])
        _, err = self.cmd('review', str(run), ok=False)
        self.assertIn('claude-round-1.md', err)
        self.assertEqual(self.state(run)['used'], 2)
        self.assertEqual(list((run / 'packets').glob('2-*')), [])

    def test_oversized_candidate_can_be_corrected_without_freezing_or_respending(self):
        run = self.start()
        self.cmd('review', str(run))
        journal = (run / 'state.json').read_bytes()
        for draft in ('🙂' * (council.MAX_INPUT_BYTES // 4 + 1), '\x01' * (48 * 1024)):
            Path('draft.md').write_text(draft)
            _, err = self.cmd('vote', str(run), '--candidate', 'draft.md', ok=False)
            self.assertIn('draft.md', err)
            self.assertEqual((run / 'state.json').read_bytes(), journal)
            self.assertFalse((run / 'candidate-v1.md').exists())
            self.assertEqual(list((run / 'packets').glob('3-*')), [])
        self.cmd('vote', str(run), '--candidate', 'candidate.md')
        self.assertEqual(self.state(run)['used'], 6)

    def test_oversized_manual_reply_can_be_corrected_within_same_packet(self):
        run = self.start('--manual', 'claude')
        self.cmd('packet', str(run), 'claude')
        journal = (run / 'state.json').read_bytes()
        response = Path('reply.txt')
        response.write_bytes(b'x' * (council.MAX_INPUT_BYTES + 1))
        _, err = self.cmd('reply', str(run), 'claude', '--file', str(response), ok=False)
        self.assertIn('reply.txt exceeds', err)
        self.assertEqual((run / 'state.json').read_bytes(), journal)
        response.write_bytes(b'x' * council.MAX_INPUT_BYTES)
        self.cmd('reply', str(run), 'claude', '--file', str(response))
        self.assertEqual(self.state(run)['status'], 'ready_for_review')
        self.assertEqual(self.state(run)['used'], 2)
