import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest


class CheckoutInitialization(unittest.TestCase):
    def setUp(self):
        self.checkout = Path(self.enterContext(tempfile.TemporaryDirectory())) / "checkout with spaces"
        scripts = self.checkout / "scripts"
        scripts.mkdir(parents=True)
        self.init = Path(shutil.copy(Path(__file__).resolve().parents[1] / "init-devbox.sh", scripts))
        self.shims = self.checkout / "bin"
        self.shims.mkdir()
        self.shim("ln", "exit 1")
        self.shim("docker", "exit 1")
        self.env = {
            key: value
            for key, value in os.environ.items()
            if key not in {"DEVBOX_HOSTNAME", "COMPOSE_PROJECT_NAME"}
        }
        self.env["PATH"] = str(self.shims) + os.pathsep + self.env["PATH"]
        self.dotenv = self.checkout / ".env"
        self.state = self.checkout / ".devbox"

    def shim(self, name, script):
        path = self.shims / name
        path.write_text("#!/bin/sh\n" + script + "\n")
        path.chmod(0o755)

    def initialize(self, *args, **environment):
        return subprocess.run([self.init, *args], cwd=self.checkout.parent, env=self.env | environment,
                              capture_output=True, text=True, timeout=15)

    def write_identity(self, hostname, *, seed=False):
        directory = self.state / "identity-seed" if seed else self.state
        directory.mkdir(parents=True, exist_ok=True)
        identity = directory / "identity.yaml"
        identity.write_text(f"services:\n  installation:\n    hostname: {hostname}\n")
        return identity

    def assert_initialized(self, result, hostname):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, f"{hostname}\n")
        self.assertEqual(result.stderr, "")

    def test_fresh_initialization_uses_project_name_without_writing_files(self):
        self.assert_initialized(self.initialize(), "checkoutwithspaces")
        self.assert_initialized(self.initialize(COMPOSE_PROJECT_NAME="named-devbox"), "named-devbox")
        quiet = self.initialize("--migrate-only")
        self.assertEqual((quiet.returncode, quiet.stdout, quiet.stderr), (0, "", ""))
        self.assertFalse(self.dotenv.exists())
        self.assertFalse(self.state.exists())

    def test_concurrent_legacy_migration_appends_once_without_hard_links(self):
        self.write_identity("existing-installation")
        original = b"DEVBOX_FRESH_BUILD=false\r\nPRESERVE='literal $VALUE'"
        self.dotenv.write_bytes(original)
        self.dotenv.chmod(0o640)
        inode = self.dotenv.stat().st_ino
        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(lambda _: self.initialize(), range(24)))
        for result in results:
            self.assert_initialized(result, "existing-installation")
        expected = original + b"\nDEVBOX_HOSTNAME=existing-installation\n"
        self.assertEqual(self.dotenv.read_bytes(), expected)
        self.assertEqual(stat.S_IMODE(self.dotenv.stat().st_mode), 0o640)
        self.assertEqual(self.dotenv.stat().st_ino, inode)
        self.assert_initialized(self.initialize(), "existing-installation")
        self.assertEqual(self.dotenv.read_bytes(), expected)
        self.assertFalse((self.checkout / ".env.devbox-init.lock").exists())

    def test_migration_prefers_final_identity_and_preserves_read_only_credentials(self):
        identity = self.write_identity("existing-installation")
        seed = self.write_identity("earlier-seed", seed=True)
        previous = {path: path.read_bytes() for path in (identity, seed)}
        creds = self.state / "credentials.env"
        creds.write_bytes(b"SAVED=keep\n")
        creds.chmod(0o400)
        self.assert_initialized(self.initialize(), "existing-installation")
        self.assertEqual(self.dotenv.read_bytes(), b"DEVBOX_HOSTNAME=existing-installation\n")
        self.assertEqual(stat.S_IMODE(self.dotenv.stat().st_mode), 0o600)
        for path, contents in previous.items():
            self.assertEqual(path.read_bytes(), contents)
        self.assertEqual(creds.read_bytes(), b"SAVED=keep\n")
        self.assertEqual(stat.S_IMODE(creds.stat().st_mode), 0o400)

    def test_interrupted_legacy_installation_uses_seed_without_generating_identity(self):
        self.write_identity("'seed-hostname'", seed=True)
        self.assert_initialized(self.initialize(), "seed-hostname")
        self.assertEqual(self.dotenv.read_bytes(), b"DEVBOX_HOSTNAME=seed-hostname\n")
        self.assertFalse((self.state / "identity.yaml").exists())
        self.assertFalse((self.state / "credentials.env").exists())

    def test_explicit_dotenv_and_environment_settings_take_precedence(self):
        self.write_identity("existing-installation")
        original = b'\xef\xbb\xbf export DEVBOX_HOSTNAME : "restored-devbox" # leave intact\r\n'
        self.dotenv.write_bytes(original)
        self.dotenv.chmod(0o400)
        self.assert_initialized(self.initialize(), "restored-devbox")
        self.assert_initialized(self.initialize(DEVBOX_HOSTNAME="shell-devbox"), "shell-devbox")
        self.assertEqual(self.dotenv.read_bytes(), original)
        self.assertEqual(stat.S_IMODE(self.dotenv.stat().st_mode), 0o400)

    def test_temporary_shell_override_keeps_legacy_hostname_as_default(self):
        self.write_identity("existing-installation")
        self.assert_initialized(self.initialize(DEVBOX_HOSTNAME="shell-devbox"), "shell-devbox")
        self.assert_initialized(self.initialize(), "existing-installation")
        self.assertEqual(self.dotenv.read_bytes(), b"DEVBOX_HOSTNAME=existing-installation\n")

    def test_migration_skips_hostname_text_inside_an_unrelated_dotenv_value(self):
        self.write_identity("existing-installation")
        original = b"OTHER='literal text\nDEVBOX_HOSTNAME=unrelated\nrest of value'\n"
        self.dotenv.write_bytes(original)
        self.assert_initialized(self.initialize(), "existing-installation")
        self.assertEqual(self.dotenv.read_bytes(), original + b"\nDEVBOX_HOSTNAME=existing-installation\n")

    def test_read_only_dotenv_without_explicit_hostname_stops_before_writing(self):
        self.write_identity("existing-installation")
        original = b"DEVBOX_FRESH_BUILD=false\n"
        self.dotenv.write_bytes(original)
        self.dotenv.chmod(0o400)
        result = self.initialize()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Cannot update .env safely", result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(self.dotenv.read_bytes(), original)
        self.assertFalse((self.checkout / ".env.devbox-init.lock").exists())

    def test_symlinked_dotenv_is_preserved_and_can_supply_a_hostname(self):
        self.write_identity("existing-installation")
        target = self.checkout / "personal.env"
        self.dotenv.symlink_to(target)
        target.write_text("PRESERVE=other\n")
        self.assertNotEqual(self.initialize().returncode, 0)
        self.assertEqual(target.read_text(), "PRESERVE=other\n")
        target.write_text("DEVBOX_HOSTNAME=personal-devbox\n")
        self.assert_initialized(self.initialize(), "personal-devbox")
        self.assertTrue(self.dotenv.is_symlink())
        self.assertEqual(target.read_text(), "DEVBOX_HOSTNAME=personal-devbox\n")

    def test_complex_standalone_setting_uses_compose_or_reports_an_actionable_error(self):
        original = "DEVBOX_HOSTNAME=${PREFIX}-devbox\n"
        self.dotenv.write_text(original)
        failure = self.initialize()
        self.assertNotEqual(failure.returncode, 0)
        self.assertEqual(failure.stdout, "")
        self.assertIn("Export the resolved DEVBOX_HOSTNAME", failure.stderr)

        self.shim("docker", """[ "$*" = "compose config --format json ai-devbox" ] || exit 1
cat <<'EOF'
{
  "services": {
    "ai-devbox": {
      "environment": {
        "hostname": "fixture-secret"
      },
      "hostname": "literal-devbox"
    },
    "dependency": {
      "hostname": "other-service"
    }
  }
}
EOF
""")
        self.assert_initialized(self.initialize(), "literal-devbox")
        self.assertEqual(self.dotenv.read_text(), original)

    def test_make_config_uses_compose_230_compatible_quiet_mode(self):
        shutil.copy(Path(__file__).resolve().parents[2] / "Makefile", self.checkout)
        self.shim("docker", '[ "$*" = "compose config --quiet" ]')
        result = subprocess.run(["make", "config"], cwd=self.checkout, env=self.env,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("hostname", result.stdout)
        self.assertEqual(result.stderr, "")


if __name__ == "__main__":
    unittest.main()
