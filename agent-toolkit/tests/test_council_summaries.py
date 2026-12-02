import contextlib
import io
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import council


class ParticipantSummaries(unittest.TestCase):
    def test_three_participants_keep_their_own_words_and_sources(self):
        with tempfile.TemporaryDirectory() as project, contextlib.chdir(project):
            self.enterContext(contextlib.redirect_stderr(io.StringIO()))
            self.enterContext(contextlib.redirect_stdout(io.StringIO()))
            self.enterContext(patch.object(council, 'probe', return_value=dict(
                available=True, automatic=True, version='fixture', reason='')))
            calls = []

            def turn(name, packet, diagnostics, timeout, *, before_dispatch):
                before_dispatch()
                number = int(diagnostics.name.split('-')[0])
                calls.append((name, number))
                if number < 3:
                    self.assertIn('## My summary', packet)
                    self.assertIn('language requested in the brief', packet)
                    summary = f'{name} tur {number}. Kademeli geçişe katılıyorum.'
                    result = f'## My summary\n\n{summary}\n\n## Details\n\nSpecific fixture details.'
                    if name == 'copilot':
                        result = f'## Proposal\n\n{summary}\n\nMy supporting details follow.'
                else:
                    self.assertIn('language requested in the brief', packet)
                    identity = re.search(r'candidate_id \("([^"]+)"\)', packet)[1]
                    result = json.dumps(dict(participant=name, candidate_id=identity,
                                             verdict='object' if name == 'claude' else 'accept',
                                             reason=f'{name} son gerekçesi.', blocking_objections=(
                                                 ['Süre ölçülmeli.'] if name == 'claude' else [])))
                diagnostics.mkdir()
                (diagnostics / 'stdout').write_text(result)
                (diagnostics / 'stderr').write_text('')
                return result

            self.enterContext(patch.object(council, 'run_participant', side_effect=turn))
            Path('brief.md').write_text('Kademeli geçişi Türkçe değerlendirin.')
            Path('candidate.md').write_text('Kademeli geçiş uygulansın.')
            self.assertEqual(council.main(['start', '--brief', 'brief.md', '--participants',
                                           'codex,claude,copilot', '--max-calls', '9']), 0)
            run, = Path('decisions').iterdir()
            self.assertEqual(council.main(['review', str(run)]), 0)
            self.assertEqual(council.main(['vote', str(run), '--candidate', 'candidate.md']), 0)
            self.assertEqual(len(calls), 9)
            report = (run / 'decision.md').read_text()
            self.assertIn('**Status** needs_user_decision', report)
            self.assertNotIn('fixture details', report)
            self.assertNotIn('supporting details', report)
            for name in ('codex', 'claude', 'copilot'):
                section = report.split(f'### {name}\n', 1)[1].split('\n#', 1)[0]
                for number in (1, 2):
                    source = f'{name}-round-{number}.md'
                    self.assertIn(f'[Full response]({source})', section)
                    original = f'{name} tur {number}. Kademeli geçişe katılıyorum.'
                    self.assertIn(original, (run / source).read_text())
                    self.assertIn('> ' + original, section)
                self.assertIn('excerpt.' if name == 'copilot' else 'participant summary.', section)
                self.assertIn(f'[Recorded vote]({name}-vote.json)', section)
                self.assertIn(f'[Original vote response](replies/3-{name}.txt)', section)
                self.assertIn(f'> {name} son gerekçesi.', section)
                self.assertEqual('> Süre ölçülmeli.' in section, name == 'claude')
            (run / 'decision.md').unlink()
            self.assertEqual(council.main(['status', str(run)]), 0)
            self.assertEqual((run / 'decision.md').read_text(), report)

    def test_partial_and_historical_reports(self):
        with tempfile.TemporaryDirectory() as project:
            root = Path(project)
            run = root / 'archived-council'
            run.mkdir()
            state = dict(project=project, participants=['codex', 'claude'], manual=['claude'],
                         max_calls=6, used=0, in_flight=None, inputs={}, calls={}, artifacts={}, transport_files={})
            c = council.Council(root, run, state)
            c.finish('blocked', 'CLI unavailable.')
            # Hash of the same closed report generated before participant summaries were introduced.
            self.assertEqual(state['artifacts']['decision.md'],
                             '13c0d4229e272152e03d93d2b41a6c5318d7df645e75604d78a3076981452d2d')
            state['participant_summaries'] = True
            c.put('codex-round-1.md', b'## My summary\n\nI object until the migration is rehearsed.')
            c.report()
            report = (run / 'decision.md').read_text()
            self.assertIn('> I object until the migration is rehearsed.', report)
            self.assertEqual(report.count('No verified response.'), 3)
            self.assertEqual(report.count('No verified vote.'), 2)
            (run / 'codex-round-1.md').write_text('Changed outside the council.')
            c.report()
            report = (run / 'decision.md').read_text()
            self.assertEqual(report.count('No verified response.'), 4)
            self.assertNotIn('> Changed outside', report)

    def test_excerpt_is_contiguous_and_labelled_if_shortened(self):
        text = 'Gerekçe ' * 120
        kind, excerpt = council.response_excerpt(f'## My summary\n{text}\n\n## Details\nEk.')
        self.assertEqual(kind, 'excerpt')
        self.assertLessEqual(len(excerpt), 600)
        self.assertTrue(text.startswith(excerpt))


if __name__ == '__main__':
    unittest.main()
