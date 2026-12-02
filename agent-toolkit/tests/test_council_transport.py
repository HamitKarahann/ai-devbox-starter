import contextlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import council_transport as transport


class ParticipantCalls(unittest.TestCase):
    def setUp(self):
        files = tempfile.TemporaryDirectory(prefix="council transport ")
        self.addCleanup(files.cleanup)
        self.root = Path(files.name)
        self.enterContext(contextlib.chdir(self.root))
        self.binary = self.root / "sample"
        self.binary.write_text(
            "#!/usr/bin/python3\n"
            "from pathlib import Path\n"
            "import os, sys, time\n"
            "if '--version' in sys.argv:\n    print('startup warning', file=sys.stderr)\n    sys.exit(print('test 1.0'))\n"
            "if '--help' in sys.argv:\n    sys.exit(print('--answer --restricted'))\n"
            "print('participant diagnostics', file=sys.stderr, flush=True)\n"
            "if '--delay' in sys.argv:\n    time.sleep(10)\n"
            "if '--fail' in sys.argv:\n    sys.exit(23)\n"
            "assert os.environ['PWD'] == os.getcwd()\n"
            "assert os.environ['DEVBOX_COUNCIL_PARTICIPANT'] == '1'\n"
            "Path('call-local-file').write_text('local')\n"
            "print(sys.stdin.read())\n"
        )
        self.binary.chmod(0o755)
        env = patch.dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"])
        env.start()
        self.addCleanup(env.stop)

    def adapter(self, flag, required="--restricted"):
        adapter = transport.Adapter(
            "sample", ("--version",), ("--help",), (required,),
            lambda prompt, work: transport.Invocation(["sample", flag], prompt),
        )
        return patch.object(transport, "adapter_for", return_value=adapter)

    def test_flags_checked_and_missing_flag_reported(self):
        with self.adapter("--answer"):
            info = transport.probe("sample")
            self.assertTrue(info["automatic"])
            self.assertEqual(info["version"], "test 1.0")
        with self.adapter("--answer", required="--restrict"):
            info = transport.probe("sample")
            self.assertTrue(info["available"])
            self.assertFalse(info["automatic"])
            self.assertIn("--restrict", info["reason"])

    def test_project_relative_path_selects_same_cli_for_probes_checks_and_turn(self):
        project_bin = self.root / "node modules" / ".bin"
        project_bin.mkdir(parents=True)
        (project_bin / "sample").symlink_to(self.binary)
        other_bin = self.root / "other"
        other_bin.mkdir()
        other_cli = other_bin / "sample"
        other_cli.write_text("#!/bin/sh\nexit 77\n")
        other_cli.chmod(0o755)
        # A companion executable located by the participant also needs the original PATH.
        helper = project_bin / "sample-helper"
        helper.write_text("#!/bin/sh\nprintf 'sample 2.0 --restricted'\n")
        helper.chmod(0o755)
        self.binary.write_text("#!/bin/sh\ncase \"$1\" in --turn) /bin/cat ;; *) exec sample-helper ;; esac\n")

        def inspect(work):
            with tempfile.TemporaryFile() as output:
                status = transport.execute(["sample", "inspect"], work, os.environ, b"", output, output, 5)
                self.assertEqual(status, 0)
                output.seek(0)
                self.assertEqual(output.read(), b"sample 2.0 --restricted")

        def prepare(prompt, work):
            inspect(work)
            return transport.Invocation(["sample", "--turn"], prompt)

        adapter = transport.Adapter("sample", ("--version",), ("--help",), ("--restricted",),
                                    prepare)
        with patch.object(transport, "adapter_for", return_value=adapter):
            for entry in ("./node modules/.bin", ""):
                with self.subTest(entry=entry), contextlib.chdir(self.root if entry else project_bin), \
                        patch.dict(os.environ, PATH=entry + os.pathsep + str(other_bin)):
                    self.assertEqual(transport.probe("sample", manual=True)["version"], "sample 2.0 --restricted")
                    self.assertTrue(transport.probe("sample")["automatic"])
                    self.assertEqual(transport.run_participant("sample", "answer", Path.cwd() / "round"), "answer")
                    self.assertEqual(os.environ["PATH"], entry + os.pathsep + str(other_bin))

    def test_relative_extra_ca_file_is_available_to_probes_and_turns(self):
        ca = Path("local certs") / "company.pem"
        ca.parent.mkdir()
        ca.write_text("fixture trust store")
        self.binary.write_text(
            '#!/bin/sh\n'
            'test "$(cat "$NODE_EXTRA_CA_CERTS")" = "fixture trust store" || exit 23\n'
            'case "$1" in --version) echo "test 1.0";; --help) echo "--restricted";; *) cat;; esac\n'
        )
        with self.adapter("--answer"), patch.dict(os.environ, NODE_EXTRA_CA_CERTS=str(ca)):
            self.assertTrue(transport.probe("sample")["automatic"])
            self.assertEqual(transport.run_participant("sample", "selected reply", self.root / "turn"), "selected reply")
            self.assertEqual(os.environ["NODE_EXTRA_CA_CERTS"], str(ca))

    def test_reply_is_isolated_from_diagnostics_and_preserves_literal_input(self):
        directory = self.root / "first call"
        prompt = "Choose option A or B.\nEvidence: 'a b' | & <x>."
        with self.adapter("--answer"):
            self.assertEqual(transport.run_participant("sample", prompt, directory), prompt)
            with self.assertRaises(FileExistsError):
                transport.run_participant("sample", "another answer", directory)
        self.assertIn("participant diagnostics", (directory / "stderr").read_text())
        self.assertNotIn("diagnostics", (directory / "stdout").read_text())
        self.assertFalse((Path.cwd() / "call-local-file").exists())

    def test_default_turn_captures_reply_after_former_deadline(self):
        elapsed = 0

        class DelayedOutput(transport.selectors.DefaultSelector):
            def select(self, timeout=None):
                nonlocal elapsed
                if not elapsed:
                    elapsed = 3600
                    return []
                return super().select(timeout)

        clock = Mock(monotonic=lambda: elapsed)
        records = self.root / "delayed reply"
        reserve = Mock()
        with self.adapter("--answer"), patch.object(transport, "time", clock), \
                patch.object(transport.selectors, "DefaultSelector", DelayedOutput):
            reply = transport.run_participant("sample", "delayed answer", records, before_dispatch=reserve)
        self.assertEqual(elapsed, 3600)
        reserve.assert_called_once_with()
        self.assertEqual(reply, "delayed answer")
        self.assertIn("participant diagnostics", (records / "stderr").read_text())

    def test_bad_profile_encoding_keeps_version_and_skips_automatic_check_for_manual(self):
        profile = self.root / "agent.md"
        profile.write_bytes(b'\xff')
        check = Mock(side_effect=lambda prompt, work: profile.read_text(encoding="utf-8"))
        adapter = transport.Adapter("sample", ("--version",), ("--help",), ("--restricted",),
                                    check)
        with patch.object(transport, "adapter_for", return_value=adapter):
            result = transport.probe("sample")
            self.assertTrue(result["available"])
            self.assertEqual(result["version"], "test 1.0")
            self.assertFalse(result["automatic"])
            self.assertIn("--manual sample", result["reason"])
            self.assertEqual(transport.probe("sample", manual=True)["version"], "test 1.0")
            check.assert_called_once()

    def test_setup_and_credential_lock_failures_are_rejected_without_reservation(self):
        def unavailable():
            raise transport.ParticipantError("credential store busy")

        def prepare(prompt, work):
            if not (self.root / "profile-ok").exists():
                raise transport.ParticipantError("private storage unavailable")
            return transport.Invocation(["sample", "--answer"], prompt, during_call=unavailable)

        adapter = transport.Adapter("sample", ("--version",), ("--help",), ("--restricted",), prepare)
        reserve = Mock()
        with patch.object(transport, "adapter_for", return_value=adapter):
            for stage, reason in (("storage", "private storage unavailable"), ("lock", "credential store busy")):
                with self.subTest(stage=stage):
                    info = transport.probe("sample")
                    self.assertTrue(info["available"])
                    self.assertFalse(info["automatic"])
                    self.assertIn(reason, info["reason"])
                    self.assertTrue(transport.probe("sample", manual=True)["available"])
                    with self.assertRaisesRegex(transport.ParticipantError, reason):
                        transport.run_participant("sample", "packet", self.root / stage, before_dispatch=reserve)
                    reserve.assert_not_called()
                    self.assertFalse((self.root / stage / "stdout").exists())
                    (self.root / "profile-ok").touch()

    def test_jsonl_participants_preserve_unicode_line_separators_in_replies(self):
        self.binary.write_text("#!/usr/bin/python3\nimport sys\nsys.stdout.buffer.write(sys.stdin.buffer.read())\n")
        answer = "First\u2028second\u2029third\u0085last"
        family = [{"type": "text", "part": {"text": answer}},
                  {"type": "step_finish", "part": {"reason": "stop"}}]
        streams = {
            "codex": [{"type": "item.completed", "item": {"type": "agent_message", "text": answer}},
                      {"type": "turn.completed"}],
            "copilot": [{"type": "assistant.message", "data": {"content": answer}},
                        {"type": "result", "exitCode": 0}],
            "opencode": family,
            "kilo": family,
        }
        for name, events in streams.items():
            adapter = transport.Adapter("sample", (), (), (),
                                        lambda prompt, work: transport.Invocation(["sample"], prompt),
                                        decode=transport.adapter_for(name).decode)
            with self.subTest(name=name), patch.object(transport, "adapter_for", return_value=adapter):
                lines = [json.dumps(event, ensure_ascii=False) for event in events]
                for ending, separator in (("lf", "\n"), ("crlf", "\r\n")):
                    self.assertEqual(transport.run_participant(name, separator.join(lines),
                                                               self.root / f"{name}-{ending}"), answer)
                with self.assertRaises(ValueError):
                    transport.run_participant(name, "\r".join(lines), self.root / f"{name}-cr")

    def test_probes_set_up_private_native_storage_before_version_and_help(self):
        self.binary.write_text("#!/usr/bin/python3\n" + textwrap.dedent("""
            import os, sys
            from pathlib import Path
            (Path(os.environ["XDG_DATA_HOME"]) / sys.argv[1]).touch()
            print("sample 1.0" if "--version" in sys.argv else "--restricted")
        """))

        def prepare(prompt, work):
            self.assertEqual({p.name for p in work.parent.iterdir() if p.is_file()}, {"--version", "--help"})
            self.assertEqual(list(work.iterdir()), [])
            return transport.Invocation(["sample"], prompt)

        adapter = transport.Adapter("sample", ("--version",), ("--help",), ("--restricted",),
                                    prepare,
                                    probe_env=lambda work: {"XDG_DATA_HOME": str(work)})
        with patch.dict(os.environ, XDG_DATA_HOME=str(self.root)), patch.object(
                transport, "adapter_for", return_value=adapter):
            self.assertTrue(transport.probe("sample")["automatic"])
        self.assertEqual(list(self.root.iterdir()), [self.binary])

    def test_probe_and_turn_ignore_project_scratch_and_git_environment(self):
        scratch = self.root / "project-scratch"
        scratch.mkdir()
        project = self.root / "nested-project"
        project.mkdir()
        (self.root / ".git").mkdir()
        (self.root / "AGENTS.md").write_text("Instructions outside the packet")
        log = self.root / "workdirs"
        self.binary.write_text("#!/usr/bin/python3\n" + textwrap.dedent("""
            import os, sys, tempfile
            from pathlib import Path
            here = Path.cwd()
            assert os.environ["PWD"] == str(here)
            assert Path(tempfile.gettempdir()) == here
            assert "GIT_WORK_TREE" not in os.environ
            with open(os.environ["TEST_LOG"], "a") as stream:
                print(here, file=stream)
            print("sample 1.0" if "--version" in sys.argv else
                  "--restricted" if "--help" in sys.argv else sys.stdin.read())
        """))
        original = Path.cwd()
        try:
            os.chdir(project)
            with patch.dict(os.environ, TMPDIR=str(scratch), TEST_LOG=str(log), GIT_WORK_TREE=str(project)), \
                    patch.object(tempfile, "tempdir", str(scratch)), self.adapter("--answer"):
                self.assertTrue(transport.probe("sample")["automatic"])
                self.assertEqual(transport.run_participant("sample", "ok", project / "call"), "ok")
        finally:
            os.chdir(original)
        paths = [Path(line) for line in log.read_text().splitlines()]
        self.assertEqual(len(paths), 3)
        for path in paths:
            self.assertFalse(path.is_relative_to(self.root))
            self.assertFalse(path.exists())
        self.assertEqual(list(scratch.iterdir()), [])

    def assert_processes_stopped(self, pids):
        for pid in pids:
            status = Path("/proc") / pid / "stat"
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                # A container init can defer reaping an orphaned grandchild.
                try:
                    if status.read_text().split(") ")[1].split()[0] == "Z":
                        break
                except FileNotFoundError:
                    break
                time.sleep(.01)
            else:
                self.fail(f"Participant process {pid} survived")

    def test_signals_cancel_child_and_grandchild_even_during_spawn(self):
        # Exercise a real process group. Deliver HUP in the gap between the OS
        # creating a child and the coordinator receiving the Popen object.
        harness = textwrap.dedent("""
            import os, signal, subprocess, sys, time
            from pathlib import Path
            from unittest.mock import patch
            sys.path.insert(0, sys.argv[1])
            import council_transport as transport
            work = Path(sys.argv[2])
            signum = int(sys.argv[3])
            original = subprocess.Popen

            class CaptureSelector(transport.selectors.DefaultSelector):
                def select(self, timeout=None):
                    (work / "capturing").touch()
                    return super().select(timeout)

            def launch(*args, **kwargs):
                child = original(*args, **kwargs)
                if signum == signal.SIGHUP:
                    deadline = time.monotonic() + 3
                    while not (work / "ready").exists() and time.monotonic() < deadline:
                        time.sleep(.01)
                    os.kill(os.getpid(), signum)
                return child
            with patch.object(subprocess, "Popen", launch), \\
                    patch.object(transport.selectors, "DefaultSelector", CaptureSelector), \\
                    (work / "stdout").open("wb") as stdout, \\
                    (work / "stderr").open("wb") as stderr:
                transport.execute([sys.executable, str(work / "worker.py")], work, os.environ, b"",
                                  stdout, stderr, None)
        """)
        for number in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=number):
                work = self.root / number.name
                work.mkdir()
                (work / "worker.py").write_text(textwrap.dedent("""
                    import os, subprocess, time
                    from pathlib import Path
                    child = subprocess.Popen(["sleep", "60"])
                    Path("pids").write_text(f"{os.getpid()} {child.pid}")
                    # The detached fixture keeps the capture pipes open after cancellation.
                    detached = subprocess.Popen(["sleep", "60"], start_new_session=True)
                    Path("detached-pid").write_text(str(detached.pid))
                    Path("ready").touch()
                    time.sleep(60)
                """))
                with subprocess.Popen([sys.executable, "-c", harness, str(Path(transport.__file__).parent),
                                       str(work), str(int(number))]) as parent:
                    try:
                        milestones = [work / "ready"]
                        if number == signal.SIGTERM:
                            milestones.append(work / "capturing")
                        deadline = time.monotonic() + 5
                        while not all(path.exists() for path in milestones) and time.monotonic() < deadline:
                            time.sleep(.01)
                        self.assertTrue(all(path.exists() for path in milestones))
                        if number == signal.SIGTERM:
                            parent.send_signal(number)
                        self.assertEqual(parent.wait(timeout=3), 128 + int(number))
                        self.assert_processes_stopped((work / "pids").read_text().split())
                    finally:
                        if (work / "pids").exists():
                            transport.kill_group(int((work / "pids").read_text().split()[0]))
                        if (work / "detached-pid").exists():
                            transport.kill_group(int((work / "detached-pid").read_text()))
                        if parent.poll() is None:
                            parent.kill()

    def test_each_stream_can_fill_its_limit_while_packet_is_still_in_flight(self):
        limit = 256 * 1024
        self.binary.write_text("#!/usr/bin/python3\n" + textwrap.dedent(f"""
            import sys
            from pathlib import Path
            Path("native-state").write_bytes(b'x' * {limit + 1})
            sys.stdout.buffer.write(b'r' * {limit})
            sys.stdout.buffer.flush()
            sys.stderr.buffer.write(b'\\xff' * {limit})
            sys.stderr.buffer.flush()
            assert sys.stdin.buffer.read() == b'p' * {limit}
        """))
        records = self.root / "call"
        reserve = Mock()
        with self.adapter("--turn"), patch.object(transport, "MAX_STREAM_BYTES", limit):
            reply = transport.run_participant("sample", "p" * limit, records, timeout=5, before_dispatch=reserve)
        reserve.assert_called_once_with()
        self.assertEqual(reply, "r" * limit)
        self.assertEqual((records / "stdout").read_bytes(), b"r" * limit)
        self.assertEqual((records / "stderr").read_bytes(), b"\xff" * limit)

    def test_overflow_on_either_live_pipe_retains_prefix_and_stops_group(self):
        limit = transport.MAX_STREAM_BYTES
        self.binary.write_text("#!/usr/bin/python3\n" + textwrap.dedent(f"""
            import os, sys, time
            from pathlib import Path
            fd = int(sys.argv[1])
            if os.fork():
                if fd == 1:
                    time.sleep(15)
                sys.exit(0)
            Path(os.environ["TEST_PIDS"]).write_text(f"{{os.getpgrp()}} {{os.getpid()}}")
            os.write(3 - fd, b'diagnostic\\r\\n')
            with os.fdopen(fd, 'wb') as noisy:
                for _ in range({limit} // 65536):
                    noisy.write(b'r' * 65536)
                noisy.flush()
                time.sleep(.05)
                noisy.write(b'!')
                noisy.flush()
                time.sleep(15)
        """))
        for fd, noisy, quiet in ((1, "stdout", "stderr"), (2, "stderr", "stdout")):
            records = self.root / noisy
            pid_file = self.root / f"{noisy}-pids"
            reserve = Mock()
            with self.subTest(stream=noisy), self.adapter(str(fd)), patch.dict(os.environ, TEST_PIDS=str(pid_file)):
                try:
                    with self.assertRaisesRegex(transport.ParticipantError, rf"{noisy} exceeded"):
                        transport.run_participant("sample", "packet", records, timeout=5, before_dispatch=reserve)
                    reserve.assert_called_once_with()
                    self.assertEqual((records / noisy).read_bytes(), b"r" * limit)
                    self.assertEqual((records / quiet).read_bytes(), b"diagnostic\r\n")
                    self.assert_processes_stopped(pid_file.read_text().split())
                finally:
                    if pid_file.exists():
                        transport.kill_group(int(pid_file.read_text().split()[0]))

    def test_overflow_retains_already_queued_bytes_on_the_other_pipe(self):
        limit = 64
        self.binary.write_text("#!/usr/bin/python3\n" + textwrap.dedent(f"""
            import os, sys
            fd = int(sys.argv[1])
            os.write(3 - fd, b'before last byte')
            os.write(fd, b'x' * {limit + 1})
        """))
        for fd, noisy, quiet in ((1, "stdout", "stderr"), (2, "stderr", "stdout")):
            class NoisyFirst(transport.selectors.DefaultSelector):
                first_poll = True

                def select(self, timeout=None):
                    if self.first_poll:
                        self.first_poll = False
                        # Wait for the atomic overflowing write. The diagnostic is
                        # already queued when the coordinator services this FD first.
                        key = next(key for key in self.get_map().values() if key.data[0] == noisy)
                        ready, _, _ = transport.select.select([key.fd], [], [], timeout)
                        return [(key, transport.selectors.EVENT_READ)] if ready else []
                    return super().select(timeout)

            records = self.root / noisy
            with self.subTest(stream=noisy), self.adapter(str(fd)), patch.object(transport, "MAX_STREAM_BYTES", limit), \
                    patch.object(transport.selectors, "DefaultSelector", NoisyFirst):
                with self.assertRaisesRegex(transport.ParticipantError, rf"{noisy} exceeded"):
                    transport.run_participant("sample", "", records, timeout=5)
                self.assertEqual((records / noisy).read_bytes(), b"x" * limit)
                self.assertEqual((records / quiet).read_bytes(), b"before last byte")

    def test_nonzero_and_timeout_preserve_diagnostics(self):
        for flag, message, timeout in (("--fail", "exited 23", 5), ("--delay", "timed out", 1)):
            with self.subTest(flag=flag), self.adapter(flag):
                directory = self.root / flag
                with self.assertRaisesRegex(transport.ParticipantError, message):
                    transport.run_participant("sample", "test", directory, timeout)
                self.assertIn("participant diagnostics", (directory / "stderr").read_text())


if __name__ == "__main__":
    unittest.main()
