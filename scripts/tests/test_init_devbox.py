import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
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
        self.env = os.environ | {"PATH": str(self.shims) + os.pathsep + os.environ["PATH"]}

    def shim(self, name, script):
        path = self.shims / name
        path.write_text("#!/bin/sh\n" + script + "\n")
        path.chmod(0o755)

    def initialize(self):
        return subprocess.run([self.init], cwd=self.checkout.parent, env=self.env,
                              capture_output=True, text=True, timeout=15)

    def test_concurrent_initialization_without_hard_links(self):
        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(lambda _: self.initialize(), range(24)))
        for result in results:
            self.assertEqual(result.returncode, 0, result.stderr)
        hostnames = {result.stdout.strip() for result in results}
        self.assertEqual(len(hostnames), 1)
        hostname, = hostnames
        self.assertRegex(hostname, r"^devbox-[0-9a-f]{32}$")
        state = self.checkout / ".devbox"
        self.assertIn(f"hostname: {hostname}\n", (state / "identity.yaml").read_text())
        creds = state / "credentials.env"
        creds.write_text("SAVED=keep\n")
        creds.chmod(0o400)
        self.assertEqual(self.initialize().stdout.strip(), hostname)
        self.assertEqual(creds.read_text(), "SAVED=keep\n")

    def test_retry_after_interruption_and_existing_checkout_identity(self):
        self.shim("mv", 'if [ "$2" = ".devbox/identity.yaml" ]; then exit 1; fi\nexec /bin/mv "$@"')
        self.assertNotEqual(self.initialize().returncode, 0)
        (self.shims / "mv").unlink()
        state = self.checkout / ".devbox"
        elected = (state / "identity-seed/identity.yaml").read_text()
        result = self.initialize()
        self.assertEqual(result.returncode, 0, result.stderr)
        saved = "services:\n  installation:\n    hostname: existing-installation\n"
        identity = state / "identity.yaml"
        self.assertEqual(identity.read_text(), elected)
        identity.write_text(saved)
        self.assertEqual(self.initialize().stdout.strip(), "existing-installation")
        self.assertEqual(identity.read_text(), saved)


if __name__ == "__main__":
    unittest.main()
