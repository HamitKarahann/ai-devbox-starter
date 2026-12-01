import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


HELPER = Path(__file__).resolve().parents[1] / 'merge-corepack-defaults.py'


class DefaultsRecovery(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cache = self.root / 'cache'
        self.cache.mkdir()
        self.settings = self.cache / 'lastKnownGood.json'
        self.snapshot = self.cache / '.devbox-defaults.json'
        self.bundled = self.root / 'bundled.json'
        self.versions = {'pnpm': '10.0.0', 'yarn': '4.0.0'}
        self.bundled.write_text(json.dumps(self.versions))

    def merge(self, *, succeeds=True):
        result = subprocess.run([sys.executable, '-I', HELPER, self.bundled, self.cache],
                                capture_output=True, text=True)
        if succeeds:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0)
        return result.stderr

    def backups(self):
        return set(self.cache.glob('lastKnownGood.json.corrupt-*'))

    def test_each_corrupt_file_is_preserved_and_repeated_startup_is_idempotent(self):
        backups = {}
        for content in (b'{"pnpm": "10.1', b'', b'\xff\x00invalid UTF-8', b'["wrong shape"]',
                        b'{"custom": NaN}', b'{"pnpm": "10.0.0", "custom": [Infinity, -Infinity]}'):
            with self.subTest(content=content):
                self.settings.write_bytes(content)
                message = self.merge()
                self.assertEqual(json.loads(self.settings.read_bytes()), self.versions)
                self.assertEqual(json.loads(self.snapshot.read_bytes()), self.versions)
                added = self.backups() - backups.keys()
                self.assertEqual(len(added), 1)
                backup = added.pop()
                self.assertIn(str(backup), message)
                backups[backup] = content
                self.merge()
                self.assertEqual({p: p.read_bytes() for p in self.backups()}, backups)

    def test_preserves_valid_user_selections_and_unrelated_settings_after_recovery(self):
        self.settings.write_bytes(b'{')
        self.merge()
        current = {'pnpm': '10.0.1', 'yarn': '4.0.0', 'custom': {'value': 'example'}}
        self.settings.write_text(json.dumps(current))
        self.bundled.write_text(json.dumps({'pnpm': '11.0.0', 'yarn': '5.0.0'}))
        self.merge()
        self.assertEqual(json.loads(self.settings.read_bytes()), current | {'yarn': '5.0.0'})
        self.assertEqual(json.loads(self.snapshot.read_bytes()), {'yarn': '5.0.0'})
        self.assertEqual([p.read_bytes() for p in self.backups()], [b'{'])

    def test_settings_io_error_is_propagated_without_writing(self):
        self.settings.mkdir()
        self.merge(succeeds=False)
        self.assertTrue(self.settings.is_dir())
        self.assertFalse(self.snapshot.exists())
        self.assertFalse(self.backups())

    @unittest.skipUnless(sys.platform == 'linux', 'Checks Linux filesystem permissions')
    def test_unreadable_settings_or_unwritable_backup_preserve_the_original_for_retry(self):
        self.root.chmod(0o755)
        self.bundled.chmod(0o644)
        self.settings.write_bytes(b'broken')
        identity = {'user': 65532, 'group': 65532, 'extra_groups': ()} if os.getuid() == 0 else {}
        for settings_mode, cache_mode in ((0o000, 0o777), (0o644, 0o555)):
            with self.subTest(settings_mode=settings_mode, cache_mode=cache_mode):
                self.settings.chmod(settings_mode)
                self.cache.chmod(cache_mode)
                try:
                    result = subprocess.run([sys.executable, '-I', '-', self.bundled, self.cache],
                                            input=HELPER.read_bytes(), capture_output=True, **identity)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(b'Permission denied', result.stderr)
                finally:
                    self.settings.chmod(0o644)
                    self.cache.chmod(0o755)
                self.assertEqual(self.settings.read_bytes(), b'broken')
                self.assertFalse(self.backups())
                self.assertFalse(self.snapshot.exists())
        self.merge()
        self.assertEqual(json.loads(self.settings.read_bytes()), self.versions)
        self.assertEqual([p.read_bytes() for p in self.backups()], [b'broken'])

    def test_invalid_bundled_defaults_or_snapshot_are_reported_before_recovery(self):
        self.settings.write_bytes(b'{"unfinished"')
        for path in (self.bundled, self.snapshot):
            with self.subTest(path=path.name):
                path.write_bytes(b'invalid')
                self.merge(succeeds=False)
                self.assertEqual(path.read_bytes(), b'invalid')
                self.assertEqual(self.settings.read_bytes(), b'{"unfinished"')
                self.assertFalse(self.backups())
                self.bundled.write_text(json.dumps(self.versions))
