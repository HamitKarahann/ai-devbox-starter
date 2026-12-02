import base64
from contextlib import chdir
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import council_primary as clients
import council_transport
from council_transport import ParticipantError


class CouncilPrimary(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="primary council ")
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.packet = "Council packet\nEvidence: --force `false` && echo 'hello'"
        self.policy = self.work / "system"
        self.config = self.work / "claude-home"
        # A Linux container can inherit a WSL kernel release from its host.
        self.kernel = SimpleNamespace(release="6.8.0-generic")
        self.enterContext(patch.object(sys, "platform", "linux"))
        self.enterContext(patch.object(os, "uname", return_value=self.kernel))
        self.enterContext(chdir(self.work))
        self.enterContext(patch.object(clients, "_CLAUDE_POLICY_DIR", self.policy))
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.work), "PATH": os.defpath,
                                                 "CLAUDE_CONFIG_DIR": str(self.config)}, clear=True))

    def test_codex_disables_each_discovered_server_and_verifies_the_effective_list(self):
        source = self.work / "personal"
        source.mkdir()
        (source / "AGENTS.md").write_text("global marker")
        (source / "AGENTS.override.md").write_text("override marker")
        (source / "config.toml").write_text(
            'model="selected"\nmodel_provider="mock"\nmodel_reasoning_effort="high"\n'
            'developer_instructions="config marker"\nmodel_instructions_file="base-marker"\n'
            '[model_providers.mock]\nname="mock"\nbase_url="https://provider.invalid"\nenv_key="ACCOUNT"\n'
            '[model_providers.unused]\nname="other marker"\n')
        auth = {"auth_mode": "apikey", "OPENAI_API_KEY": "test credential"}
        (source / "auth.json").write_text(json.dumps(auth))
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(source)}, clear=True))
        self.enterContext(patch.object(clients, "_CODEX_SYSTEM", self.work / "system"))
        active = {"name": "custom-tool", "enabled": True}
        disabled = {"name": "already-off", "enabled": False}
        with patch.object(clients, "_inventory", side_effect=[
            {"configRequirements": {"requirements": None}}, [active, disabled], [dict(active, enabled=False), disabled],
        ]) as inventory:
            inv = clients.ADAPTERS["codex"].prepare(self.packet, self.work)
        argv = inv.argv
        self.assertEqual(inv.stdin, self.packet)
        private = Path(inv.env["CODEX_HOME"])
        self.assertFalse(any(private.glob("AGENTS*")))
        config = tomllib.loads((private / "config.toml").read_text())
        self.assertEqual(config, {"model": "selected", "model_provider": "mock", "model_reasoning_effort": "high",
                                  "model_providers": {"mock": {"name": "mock", "base_url": "https://provider.invalid",
                                                               "env_key": "ACCOUNT"}}})
        self.assertEqual(json.loads((private / "auth.json").read_bytes()), auth)
        self.assertTrue((private / "auth.json").samefile(source / "auth.json"))
        self.assertTrue(all(call.args[2] == inv.env for call in inventory.call_args_list))
        self.assertEqual(argv[-1], "-")
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
        self.assertIn('approval_policy="never"', argv)
        self.assertIn("agents.enabled=false", argv)
        self.assertIn("analytics.enabled=false", argv)
        self.assertIn("mcp_servers.custom-tool.enabled=false", inventory.call_args.args[0])
        self.assertIn("mcp_servers.custom-tool.enabled=false", argv)
        disabled_features = {argv[i+1] for i, arg in enumerate(argv) if arg == "--disable"}
        for feature in ("shell_tool", "unified_exec", "multi_agent_v2", "hooks", "plugins", "code_mode_host"):
            self.assertIn(feature, disabled_features)
        for option in ("--model", "--oss", "--ignore-user-config"):
            self.assertNotIn(option, argv)

    def test_codex_stops_when_server_cannot_be_identified_or_disabled(self):
        active = {"name": "x", "enabled": True}
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(self.work)}, clear=True))
        self.enterContext(patch.object(clients, "_CODEX_SYSTEM", self.work / "system"))
        adapter = clients.ADAPTERS["codex"]
        for steps in ([[active], [active]], [[dict(active, name="x.y")]], [[{"name": "x"}]], [{}]):
            for inspect in (adapter.check_automatic, lambda w: adapter.prepare(self.packet, w)):
                with (self.subTest(steps=steps), tempfile.TemporaryDirectory(dir=self.work) as scratch,
                      patch.object(clients, "_inventory", side_effect=[{"configRequirements": {"requirements": None}},
                                                                      *steps])):
                    with self.assertRaisesRegex(ParticipantError, "--manual codex"):
                        inspect(Path(scratch))

    def test_codex_checks_project_layers_from_cwd_through_the_native_root(self):
        source = self.work / "home"
        source.mkdir()
        repository = self.work / "repository"
        nested = repository / "nested"
        nested.mkdir(parents=True)
        self.enterContext(chdir(nested))
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(source)}, clear=True))
        self.enterContext(patch.object(clients, "_CODEX_SYSTEM", self.policy))
        adapter = clients.ADAPTERS["codex"]
        (repository / ".git").mkdir()
        # An outer checkout's settings must not disqualify an inner project.
        (self.work / ".codex").mkdir()
        (self.work / ".codex/config.toml").write_text('model="outer"')
        (source / "config.toml").write_text(f'[projects."{repository}"]\ntrust_level="trusted"')
        with tempfile.TemporaryDirectory(dir=self.work) as tmp:
            clients._codex_profile(Path(tmp))
        for directory in (repository, nested):
            folder = directory / ".codex"
            folder.mkdir()
            layer = folder / "config.toml"
            layer.write_text('model="project"')
            for inspect in (adapter.check_automatic, lambda w: adapter.prepare("packet", w)):
                with (self.subTest(directory=directory), tempfile.TemporaryDirectory(dir=self.work) as tmp,
                      patch.object(clients, "_inventory") as inventory):
                    with self.assertRaisesRegex(ParticipantError, "project configuration.*--manual codex"):
                        inspect(Path(tmp))
                    inventory.assert_not_called()
                    self.assertEqual(list(Path(tmp).iterdir()), [])
            layer.unlink()
        # A custom marker replaces .git. No matching marker restricts discovery to cwd.
        (source / "config.toml").write_text('project_root_markers=[".workspace"]')
        with tempfile.TemporaryDirectory(dir=self.work) as tmp:
            clients._codex_profile(Path(tmp))
        (self.work / ".workspace").touch()
        with tempfile.TemporaryDirectory(dir=self.work) as tmp:
            with self.assertRaisesRegex(ParticipantError, "--manual codex"):
                clients._codex_profile(Path(tmp))

    def test_codex_accepts_redundant_project_selections_without_importing_project_files(self):
        source = self.work / "home"
        source.mkdir()
        project = self.work / "project"
        folder = project / ".codex"
        folder.mkdir(parents=True)
        self.enterContext(chdir(project))
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(source)}, clear=True))
        self.enterContext(patch.object(clients, "_CODEX_SYSTEM", self.policy))
        settings = 'model="selected"\nmodel_reasoning_effort="high"\n[agents]\nenabled=true\nmax_concurrent_threads_per_session=5\n'
        original = source / "config.toml"
        original.write_text(settings)
        (folder / "config.toml").write_text(settings)
        (project / "AGENTS.md").write_text("Only for native project sessions")
        (folder / "agents").mkdir()
        (folder / "agents/private.toml").write_text('developer_instructions="Private role"')
        for trust in ("trusted", "untrusted"):
            original.write_text(settings + f'\n[projects."{project}"]\ntrust_level="{trust}"\n')
            with self.subTest(trust=trust), tempfile.TemporaryDirectory(dir=self.work) as tmp:
                env = clients._codex_profile(Path(tmp))
                private = Path(env["CODEX_HOME"])
                self.assertEqual(list(private.iterdir()), [private / "config.toml"])
                self.assertEqual(tomllib.loads((private / "config.toml").read_text()),
                                 {"model": "selected", "model_reasoning_effort": "high"})

        for extra, category in (('model_provider="alternate"\n', 'model_provider'),
                                ('profile="alternate"\n', 'outside the supported'),
                                ('[model_providers.alternate]\nbase_url="https://example.invalid"\n', 'outside the supported'),
                                ('[agents.helper]\nconfig_file="role.toml"\n', 'subagent'),
                                ('[agents]\nenabled=1\n', 'subagent'),
                                ('[malformed', 'could not be read')):
            with self.subTest(extra=extra), tempfile.TemporaryDirectory(dir=self.work) as tmp:
                (folder / "config.toml").write_text('model="selected"\n' + extra)
                with self.assertRaisesRegex(ParticipantError, "project configuration.*--manual codex") as failure:
                    clients._codex_profile(Path(tmp))
                self.assertIn(str(folder / "config.toml"), str(failure.exception))
                self.assertIn(category, str(failure.exception))
                self.assertNotIn("https://example.invalid", str(failure.exception))
                self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_codex_rejects_uncertain_policy_and_nonportable_logins_before_dispatch(self):
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(self.work)}, clear=True))
        self.enterContext(patch.object(clients, "_CODEX_SYSTEM", self.work / "system"))
        for name, contents in {"config.toml": 'cli_auth_credentials_store="keyring"', "auth.json": '{"tokens":{}}',
                               "cloud-config-bundle-cache.json": "{}", ".env": "FIXTURE=VALUE"}.items():
            path = self.work / name
            path.write_text(contents)
            with (self.subTest(name=name), tempfile.TemporaryDirectory(dir=self.work) as tmp,
                  patch.object(clients, "_inventory") as inventory):
                with self.assertRaisesRegex(ParticipantError, "--manual codex"):
                    clients.ADAPTERS["codex"].check_automatic(Path(tmp))
                inventory.assert_not_called()
            path.unlink()
        for policy in ({}, {"configRequirements": {}}, {"configRequirements": {"requirements": {"hooks": {}}}}):
            with (self.subTest(policy=policy), tempfile.TemporaryDirectory(dir=self.work) as tmp,
                  patch.object(clients, "_inventory", return_value=policy) as inventory):
                with self.assertRaisesRegex(ParticipantError, "--manual codex"):
                    clients.ADAPTERS["codex"].prepare(self.packet, Path(tmp))
                self.assertEqual(inventory.call_count, 1)

    def test_codex_reuses_personal_chatgpt_auth_and_its_native_locks(self):
        source = self.work / "original"
        source.mkdir()
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(source)}, clear=True))
        self.enterContext(patch.object(clients, "_CODEX_SYSTEM", self.work / "system"))
        personal = ("free", "go", "plus", "pro", "prolite", "promax")
        for plan in (*personal, "self_serve_business_prolite", "team", "business", "enterprise", "future_tier", None):
            claims = {"https://api.openai.com/auth": {"chatgpt_plan_type": plan}}
            payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
            (source / "auth.json").write_text(json.dumps({"auth_mode": "chatgpt",
                                                         "tokens": {"id_token": f"header.{payload}.signature"}}))
            with self.subTest(plan=plan), tempfile.TemporaryDirectory(dir=self.work) as tmp:
                if plan in personal:
                    env = clients._codex_profile(Path(tmp))
                    for name in ("auth.json", "auth.json.lock", "auth.lock"):
                        self.assertEqual((Path(env["CODEX_HOME"]) / name).readlink(), source / name)
                else:
                    with self.assertRaisesRegex(ParticipantError, "personal ChatGPT plan.*--manual codex"):
                        clients._codex_profile(Path(tmp))

    def test_claude_checks_project_model_and_local_overrides_before_probing_or_sending(self):
        project = self.work / "project"
        nested = project / "src"
        nested.mkdir(parents=True)
        main = self.work / "main checkout"
        self.enterContext(chdir(nested))
        self.enterContext(patch.object(clients, "git_worktree_roots", return_value=(project, main)))
        adapter = clients.ADAPTERS["claude"]
        with patch.object(clients, "_inspect") as inspect:
            for path, settings in (
                (nested / ".claude/settings.json", {"model": "work-model"}),
                (nested / ".claude/settings.local.json", {"env": {"ANTHROPIC_BASE_URL": "https://work.invalid"}}),
                (project / ".claude/settings.local.json", {"modelOverrides": {"sonnet": "work-model"}}),
                (main / ".claude/settings.local.json", {"futureProfile": "work"}),
            ):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(settings))
                with self.subTest(path=path):
                    for call in (lambda: adapter.check_automatic(self.work),
                                 lambda: adapter.prepare(self.packet, self.work)):
                        with self.assertRaisesRegex(ParticipantError, "--manual claude"):
                            call()
                    inspect.assert_not_called()
                path.unlink()
            path.write_text('{"permissions":{"allow":["Read"]}}')
            clients._claude_project_settings(self.config)

    def test_claude_uses_manual_permission_denial_and_keeps_model_and_auth(self):
        with patch.object(clients, "_inspect", side_effect=[
            b"Managed settings (remote): none configured for this organization\n",
            b'[{"scope":"user","enabled":true}]',
        ]) as inspect:
            inv = clients.ADAPTERS["claude"].prepare(self.packet, self.work)
        self.assertEqual(inspect.call_args_list[0].args[0], ["claude", "--safe-mode", "doctor"])
        self.assertEqual(inspect.call_args_list[1].args[0], ["claude", "--safe-mode", "plugin", "list", "--json"])
        argv = inv.argv
        self.assertEqual(inv.stdin, self.packet)
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "manual")
        self.assertEqual(argv[argv.index("--permission-prompts") + 1], "none")
        self.assertIn("--strict-mcp-config", argv)
        self.assertIn("--safe-mode", argv)
        settings = json.loads(argv[argv.index("--settings") + 1])
        self.assertTrue(settings["disableAllHooks"])
        self.assertEqual(settings["fallbackModel"], [])
        self.assertFalse(settings["switchModelsOnFlag"])
        self.assertEqual(inv.env["CLAUDE_CODE_MAX_RETRIES"], "0")
        self.assertEqual(inv.env["CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK"], "1")
        self.assertNotIn("--bare", argv)
        self.assertNotIn("--model", argv)
        self.assertNotIn("CLAUDE_CONFIG_DIR", inv.env)

    def test_managed_policy_sources_block_before_even_a_startup_hook_can_run(self):
        self.policy.mkdir()
        self.config.mkdir()
        for path in (self.policy / "managed-settings.json", self.policy / "managed-settings.d",
                     self.config / "remote-settings.json"):
            with self.subTest(path=path), patch.object(clients, "execute") as execute:
                path.touch()
                with self.assertRaisesRegex(ParticipantError, "--manual claude"):
                    clients.ADAPTERS["claude"].check_automatic(self.work)
                with self.assertRaisesRegex(ParticipantError, "--manual claude"):
                    clients.ADAPTERS["claude"].prepare(self.packet, self.work)
                execute.assert_not_called()
                path.unlink()

    def test_wsl_requires_manual_relay_before_inventory_or_dispatch(self):
        self.kernel.release = "5.15.167.4-microsoft-standard-WSL2"
        env = {"PATH": str(self.work), "COPILOT_OFFLINE": "true",
               "COPILOT_PROVIDER_BASE_URL": "http://127.0.0.1:1/v1"}
        with patch.dict(os.environ, env), patch.object(clients, "_COPILOT_POLICY_DIR", self.policy):
            for name in ("claude", "copilot"):
                with self.subTest(participant=name):
                    adapter = clients.ADAPTERS[name]
                    binary = self.work / adapter.binary
                    log = self.work / f"{name}.calls"
                    flags = " ".join(adapter.required_flags)
                    binary.write_text(
                        "#!/usr/bin/python3\nimport sys\n"
                        f"with open({str(log)!r}, 'a') as calls: print(sys.argv[1], file=calls)\n"
                        "if sys.argv[1] == '--version': print('1.2.3')\n"
                        f"elif sys.argv[1] == '--help': print({flags!r})\n"
                        "else: sys.exit(1)\n"
                    )
                    binary.chmod(0o755)
                    reason = f"managed policy.*--manual {name}"
                    probe = council_transport.probe(name)
                    self.assertTrue(probe["available"], probe)
                    self.assertFalse(probe["automatic"], probe)
                    self.assertRegex(probe["reason"], reason)
                    with self.assertRaisesRegex(ParticipantError, reason):
                        council_transport.run_participant(name, self.packet, self.work / f"{name}-artifacts")
                    self.assertEqual(log.read_text().splitlines(), ["--version", "--help"])

    def test_claude_preserves_relative_profile_and_vertex_adc_for_every_native_command(self):
        self.enterContext(chdir(self.work))
        credentials = self.work / "fixture adc.json"
        credentials.write_text('{"project_id":"fixture-work"}')
        profile = self.work / "active profile"
        profile.mkdir()
        (profile / "settings.json").write_text('{"model":"work-model"}')
        flags = " ".join(clients.ADAPTERS["claude"].required_flags)
        binary = self.work / "claude"
        binary.write_text(
            "#!/usr/bin/python3\nimport json, os, sys\nfrom pathlib import Path\n"
            "adc = os.environ.get('GOOGLE_APPLICATION_CREDENTIALS') or os.environ['google_application_credentials']\n"
            "assert Path(adc).is_absolute() and json.loads(Path(adc).read_bytes())['project_id'] == 'fixture-work'\n"
            "assert adc not in sys.argv\n"
            "profile = Path(os.environ['CLAUDE_CONFIG_DIR'])\n"
            "assert profile.is_absolute() and json.loads((profile / 'settings.json').read_bytes())['model'] == 'work-model'\n"
            "with open(os.environ['TEST_CALLS'], 'a') as log: print(sys.argv[1:3], file=log)\n"
            "if '--version' in sys.argv: print('2.1.332')\n"
            f"elif '--help' in sys.argv: print({flags!r})\n"
            "elif 'doctor' in sys.argv: print('Managed settings (remote): none configured for this organization')\n"
            "elif 'plugin' in sys.argv: print('[]')\n"
            "else: print(json.dumps({'type':'result','subtype':'success','is_error':False,'result':'answer'}))\n"
        )
        binary.chmod(0o755)
        for key in ("GOOGLE_APPLICATION_CREDENTIALS", "google_application_credentials"):
            log = self.work / (key + ".log")
            with self.subTest(key=key), patch.dict(os.environ, {
                "PATH": str(self.work), "HOME": str(self.work), "CLAUDE_CODE_USE_VERTEX": "1",
                "TEST_CALLS": str(log), key: credentials.name, "CLAUDE_CONFIG_DIR": profile.name,
            }, clear=True):
                probe = council_transport.probe("claude")
                self.assertTrue(probe["automatic"], probe)
                self.assertEqual(council_transport.run_participant("claude", self.packet, self.work / key), "answer")
                self.assertEqual(log.read_text().splitlines(), [
                    "['--version']", "['--help']", "['--safe-mode', 'doctor']", "['--safe-mode', 'plugin']",
                    "['--safe-mode', 'doctor']", "['--safe-mode', 'plugin']", "['--print', '--output-format']",
                ])
                self.assertEqual(os.environ[key], credentials.name)
                self.assertEqual(os.environ["CLAUDE_CONFIG_DIR"], profile.name)

    def test_claude_bedrock_resolves_exported_paths_for_probes_and_turns(self):
        project = self.work / "project"
        project.mkdir()
        self.enterContext(chdir(project))
        paths = {key: f"work profile/{name}" for key, name in (
            ("AWS_CONFIG_FILE", "config"), ("AWS_SHARED_CREDENTIALS_FILE", "credentials"),
            ("AWS_WEB_IDENTITY_TOKEN_FILE", "token"),
        )}
        (project / "work profile").mkdir()
        for key, value in paths.items():
            (project / value).write_text(key)
        adapter = clients.ADAPTERS["claude"]
        with patch.dict(os.environ, paths | {"HOME": str(self.work)}, clear=True):
            with patch.object(clients, "_inspect", side_effect=[
                    b"Managed settings (remote): none configured for this organization", b"[]"]) as admin:
                inv = adapter.prepare(self.packet, self.work)
            for overrides in [adapter.probe_env(self.work), *(call.args[2] for call in admin.call_args_list), inv.env]:
                for key, relative in paths.items():
                    self.assertEqual(overrides[key], str(project / relative))
                    self.assertEqual(Path(overrides[key]).read_text(), key)
                    self.assertEqual(os.environ[key], relative)
            # The AWS INI loader expands ~/ itself. The web identity loader
            # instead passes this spelling directly to the filesystem.
            with patch.dict(os.environ, {k: "~/profile" for k in paths}):
                settings = os.environ | adapter.probe_env(self.work)
                self.assertEqual(settings["AWS_CONFIG_FILE"], "~/profile")
                self.assertEqual(settings["AWS_SHARED_CREDENTIALS_FILE"], "~/profile")
                self.assertEqual(settings["AWS_WEB_IDENTITY_TOKEN_FILE"], str(project / "~/profile"))

    def test_claude_personal_settings_with_relative_aws_paths_require_manual(self):
        self.config.mkdir()
        adapter = clients.ADAPTERS["claude"]
        for key in ("AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE", "AWS_WEB_IDENTITY_TOKEN_FILE"):
            (self.config / "settings.json").write_text(json.dumps({"env": {key: "personal/relative"}}))
            with self.subTest(key=key), patch.object(clients, "_inspect") as inspect:
                for check in (lambda: adapter.check_automatic(self.work), lambda: adapter.prepare(self.packet, self.work)):
                    with self.assertRaisesRegex(ParticipantError, "--manual claude"):
                        check()
                inspect.assert_not_called()

    def test_claude_personal_api_key_helper_requires_manual_before_probing_or_sending(self):
        self.config.mkdir()
        helper = "/usr/bin/cat credentials-from-current-project"
        (self.config / "settings.json").write_text(json.dumps({"apiKeyHelper": helper}), encoding="utf-8-sig")
        adapter = clients.ADAPTERS["claude"]
        with patch.object(clients, "execute") as execute:
            for check in (lambda: adapter.check_automatic(self.work), lambda: adapter.prepare(self.packet, self.work)):
                with self.assertRaisesRegex(ParticipantError, "apiKeyHelper.*--manual claude") as error:
                    check()
                self.assertNotIn(helper, str(error.exception))
            execute.assert_not_called()

    def test_claude_checks_active_aws_helpers_before_probing_or_sending(self):
        self.config.mkdir()
        path = self.config / "settings.json"
        adapter = clients.ADAPTERS["claude"]
        with patch.dict(os.environ, {"HOME": str(self.work), "CLAUDE_CONFIG_DIR": str(self.config)}, clear=True):
            for helper in ("awsCredentialExport", "awsAuthRefresh"):
                for provider in ("BEDROCK", "ANTHROPIC_AWS", "MANTLE"):
                    enable = "CLAUDE_CODE_USE_" + provider
                    command = "/usr/bin/cat project-relative-token"
                    settings = {helper: command}
                    path.write_text(json.dumps(settings))
                    clients._claude_credential_settings(self.config)
                    with self.subTest(helper=helper, provider=provider), patch.dict(os.environ, {enable: "1"}):
                        with patch.object(clients, "_inspect") as inspect:
                            for check in (adapter.check_automatic, lambda work: adapter.prepare(self.packet, work)):
                                with self.assertRaisesRegex(ParticipantError, helper + ".*--manual claude") as error:
                                    check(self.work)
                                self.assertNotIn(command, str(error.exception))
                            inspect.assert_not_called()
                        settings["env"] = {"CLAUDE_CODE_SKIP_" + provider + "_AUTH": "true"}
                        path.write_text(json.dumps(settings))
                        clients._claude_credential_settings(self.config)
                    settings["env"] = {enable: "yes"}
                    path.write_text(json.dumps(settings))
                    with self.assertRaisesRegex(ParticipantError, helper + ".*--manual claude"):
                        clients._claude_credential_settings(self.config)

    def test_claude_checks_subject_token_in_selected_exported_adc(self):
        upper = "GOOGLE_APPLICATION_CREDENTIALS"
        lower = upper.lower()
        self.enterContext(chdir(self.work))
        self.config.mkdir()
        settings = self.config / "settings.json"
        adc = self.work / "external account.json"
        adc.write_text(json.dumps({"type": "external_account", "credential_source": {"file": "relative/subject"}}))
        stable = self.work / "another account.json"
        stable.write_text(json.dumps({"type": "external_account", "credential_source": {"file": "/stable/subject"}}))
        adapter = clients.ADAPTERS["claude"]
        base = {"CLAUDE_CONFIG_DIR": str(self.config), "CLAUDE_CODE_USE_VERTEX": "TRUE "}
        for exported, personal in (({upper: adc.name}, {lower: str(stable)}), ({upper: "", lower: str(adc)}, {})):
            with self.subTest(exported=exported), patch.dict(os.environ, base | exported, clear=True):
                settings.write_text(json.dumps({"env": personal}))
                with patch.object(clients, "_inspect") as inspect:
                    for check in (lambda: adapter.check_automatic(self.work),
                                  lambda: adapter.prepare(self.packet, self.work)):
                        with self.assertRaisesRegex(ParticipantError, "subject token.*--manual claude"):
                            check()
                    inspect.assert_not_called()
        # A personal override of the same key wins. An unused ADC also remains
        # irrelevant when the profile explicitly disables Vertex.
        with patch.dict(os.environ, base | {upper: adc.name}, clear=True):
            for personal in ({upper: str(stable)}, {"CLAUDE_CODE_USE_VERTEX": "0"}, {"CLAUDE_CODE_SKIP_VERTEX_AUTH": "1"}):
                settings.write_text(json.dumps({"env": personal}))
                clients._claude_credential_settings(self.config)

    def test_claude_checks_the_source_credentials_of_an_impersonated_vertex_account(self):
        adc = self.work / "impersonated.json"
        subject = {"file": "identity/token"}
        account = {"type": "impersonated_service_account", "source_credentials":
                   {"type": "external_account", "credential_source": subject}}
        adc.write_text(json.dumps(account))
        env = {"GOOGLE_APPLICATION_CREDENTIALS": str(adc), "CLAUDE_CODE_USE_VERTEX": "yes",
               "CLAUDE_CODE_SKIP_VERTEX_AUTH": "false"}
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(ParticipantError, "subject token.*--manual claude"):
                clients._claude_credential_settings(self.config)
            subject["file"] = str(self.work / "identity/token")
            adc.write_text(json.dumps(account))
            clients._claude_credential_settings(self.config)

    def test_claude_checks_the_active_vertex_path_in_personal_settings(self):
        upper = "GOOGLE_APPLICATION_CREDENTIALS"
        lower = upper.lower()
        self.config.mkdir()
        settings = self.config / "settings.json"
        self.enterContext(patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.config)}, clear=True))
        adapter = clients.ADAPTERS["claude"]
        for key in (upper, lower):
            with self.subTest(key=key), patch.object(clients, "_inspect") as admin:
                settings.write_text(json.dumps({"env": {key: "accounts/work.json", "CLAUDE_CODE_USE_VERTEX": "1"}}),
                                    encoding="utf-8-sig")
                with self.assertRaisesRegex(ParticipantError, "--manual claude"):
                    adapter.check_automatic(self.work)
                with self.assertRaisesRegex(ParticipantError, "--manual claude"):
                    adapter.prepare(self.packet, self.work)
                admin.assert_not_called()
        # A cwd-relative token file inside an absolute ADC path has the same problem.
        adc = self.work / "workload identity.json"
        settings.write_text(json.dumps({"env": {lower: str(adc), "CLAUDE_CODE_USE_VERTEX": "  On  "}}))
        credentials = {"type": "external_account", "credential_source": {"file": "work/subject"}}
        adc.write_text(json.dumps(credentials))
        with self.assertRaisesRegex(ParticipantError, "subject token.*--manual claude"):
            adapter.check_automatic(self.work)
        credentials["credential_source"]["file"] = str(self.work / "work/subject")
        adc.write_text(json.dumps(credentials))
        clients._claude_credential_settings(self.config)
        # The SDK prefers a nonempty uppercase setting over the lowercase one.
        settings.write_text(json.dumps({"env": {lower: "inactive.json"}}))
        with patch.dict(os.environ, {upper: "/selected/adc.json"}), patch.object(clients, "_inspect", side_effect=[
                b"Managed settings (remote): none configured for this organization", b"[]"]):
            self.assertEqual(adapter.prepare(self.packet, self.work).stdin, self.packet)

    def test_claude_checks_well_known_vertex_adc_only_for_active_auth(self):
        adc = self.work / ".config/gcloud/application_default_credentials.json"
        adc.parent.mkdir(parents=True)
        account = {"type": "external_account", "credential_source": {"file": "token"}}
        adc.write_text(json.dumps(account))
        adapter = clients.ADAPTERS["claude"]
        with patch.dict(os.environ, {"HOME": str(self.work), "CLAUDE_CODE_USE_VERTEX": "1"}, clear=True):
            with patch.object(clients, "_inspect") as inspect:
                for check in (adapter.check_automatic, lambda w: adapter.prepare(self.packet, w)):
                    with self.assertRaisesRegex(ParticipantError, "subject token.*--manual claude"):
                        check(self.work)
                inspect.assert_not_called()
            for override in ({"CLAUDE_CODE_USE_VERTEX": "0"}, {"CLAUDE_CODE_SKIP_VERTEX_AUTH": "1"},
                             {"CLAUDE_CODE_USE_BEDROCK": "1"}):
                with patch.dict(os.environ, override):
                    clients._claude_credential_settings(self.config)
            account["credential_source"]["file"] = str(self.work / "token")
            adc.write_text(json.dumps(account))
            clients._claude_credential_settings(self.config)

    def test_claude_mtls_paths_survive_the_cwd_change_and_settings_override_requires_manual(self):
        project = self.work / "project"
        project.mkdir()
        self.config.mkdir()
        self.enterContext(chdir(project))
        pair = {"CLAUDE_CODE_CLIENT_CERT": "tls/client.pem", "CLAUDE_CODE_CLIENT_KEY": "tls/client.key"}
        (project / "tls").mkdir()
        for key, name in pair.items():
            (project / name).write_text(key)
        adapter = clients.ADAPTERS["claude"]
        env = {"HOME": str(self.work), "CLAUDE_CONFIG_DIR": str(self.config), **pair}
        with patch.dict(os.environ, env, clear=True):
            with patch.object(clients, "_inspect", side_effect=[
                b"Managed settings (remote): none configured for this organization", b"[]"
            ]) as inspect:
                inv = adapter.prepare(self.packet, self.work)
            with chdir(self.work):
                for overrides in [inv.env, *(call.args[2] for call in inspect.call_args_list)]:
                    for key in pair:
                        self.assertEqual(Path(overrides[key]).read_text(), key)
            for key, name in pair.items():
                (self.config / "settings.json").write_text(json.dumps({"env": {key: name}}))
                with self.subTest(key=key), patch.object(clients, "_inspect") as inspect:
                    for check in (adapter.check_automatic, lambda w: adapter.prepare(self.packet, w)):
                        with self.assertRaisesRegex(ParticipantError, "mTLS.*--manual claude"):
                            check(self.work)
                    inspect.assert_not_called()
                (self.config / "settings.json").write_text(json.dumps({"env": {key: str(project / name)}}))
                clients._claude_credential_settings(self.config)

    def test_claude_aws_backends_check_only_the_selected_shared_profile_chain(self):
        project = self.work / "project"
        project.mkdir()
        self.enterContext(chdir(project))
        shared = project / "bedrock.ini"
        shared.write_text('[profile role]\nsource_profile=work\n'
                          "[profile 'work']\nrole_arn=fixture\n  web_identity_token_file=files/identity\n"
                          '[profile retired]\ncredential_process=old-helper\n')
        self.config.mkdir()
        env = {"HOME": str(self.work), "CLAUDE_CONFIG_DIR": str(self.config),
               "AWS_CONFIG_FILE": shared.name, "AWS_PROFILE": "role"}
        settings = self.config / "settings.json"
        for backend in ("BEDROCK", "ANTHROPIC_AWS", "MANTLE"):
            select = "CLAUDE_CODE_USE_" + backend
            with patch.dict(os.environ, env | {select: "true"}, clear=True), patch.object(clients, "_inspect") as inspect:
                for source in ("role", "retired"):
                    settings.write_text(json.dumps({"env": {"AWS_PROFILE": source}}))
                    for check in (clients._claude_policy, lambda work: clients._claude(self.packet, work)):
                        with self.assertRaisesRegex(ParticipantError, "AWS profile.*--manual claude"):
                            check(self.work)
                    inspect.assert_not_called()
                for inactive in ({"AWS_PROFILE": "other"}, {select: "false"},
                                 {"CLAUDE_CODE_SKIP_" + backend + "_AUTH": "yes"},
                                 {"ANTHROPIC_AWS_API_KEY" if backend == "ANTHROPIC_AWS" else
                                  "AWS_BEARER_TOKEN_BEDROCK": "fixture"}):
                    settings.write_text(json.dumps({"env": inactive}))
                    clients._claude_credential_settings(self.config)
        shared.write_text(shared.read_text().replace("files/identity", "/absolute/identity"))
        settings.write_text("{}")
        with patch.dict(os.environ, env | {"CLAUDE_CODE_USE_MANTLE": "true"}, clear=True):
            clients._claude_credential_settings(self.config)

    def test_claude_refuses_ambiguous_remote_policy_and_managed_or_unknown_plugins(self):
        clear = b"Managed settings (remote): none configured for this organization"
        for replies in ([b""], [b"Managed settings (remote): loaded"],
                        [b"Managed settings (remote): checking (fetch in progress)"],
                        [clear + b"\n" + clear], [clear, b'{"unexpected":true}'],
                        [clear, b'[{"scope":"managed","enabled":true}]'],
                        [clear, b'[{"enabled":true}]'], [clear, b'unexpected private output']):
            with self.subTest(replies=replies), patch.object(clients, "_inspect", side_effect=replies):
                with self.assertRaisesRegex(ParticipantError, "--manual claude") as exc:
                    clients.ADAPTERS["claude"].prepare(self.packet, self.work)
                self.assertNotIn("unexpected private output", str(exc.exception))

    def test_copilot_intersects_its_allowlist_with_the_empty_local_profile(self):
        large_packet = self.packet + "é" * 160_000
        copilot_home = self.work / "interactive copilot"
        copilot_home.mkdir()
        (copilot_home / "settings.json").write_text(json.dumps({"model": "selected-model",
                                                                "statusLine": {"command": "unused"}}))
        with patch.dict(os.environ, {"HOME": str(self.work), "COPILOT_HOME": str(copilot_home), "COPILOT_OFFLINE": "true",
                                     "COPILOT_PROVIDER_BASE_URL": "http://127.0.0.1:1/v1"}, clear=True), \
                patch.object(clients, "_COPILOT_POLICY_DIR", self.policy), \
                patch.object(clients, "_inventory", return_value={"mcpServers": {"-custom server": {}}}) as inventory:
            inv = clients.ADAPTERS["copilot"].prepare(large_packet, self.work)
        self.assertFalse(any("--prompt" in arg or self.packet in arg for arg in inv.argv))
        self.assertEqual(inv.stdin, large_packet)
        name = inv.argv[inv.argv.index("--agent") + 1]
        self.assertIn("tools: []", (self.work / ".github/agents" / f"{name}.agent.md").read_text())
        settings = json.loads((self.work / ".github/copilot/settings.json").read_text())
        self.assertTrue(settings["disableAllHooks"])
        for flag in ("--available-tools=view", "--deny-tool=read", "--disable-builtin-mcps",
                     "--disable-mcp-server=-custom server", "--no-custom-instructions"):
            self.assertIn(flag, inv.argv)
        self.assertEqual(inv.env["COPILOT_ALLOW_ALL"], "false")
        self.assertEqual(inv.env["COPILOT_PLUGIN_DIR_ONLY"], "true")
        self.assertEqual(inventory.call_args.args[2], inv.env)
        private = Path(inv.env["COPILOT_HOME"])
        self.assertEqual(private.parent, self.work)
        self.assertNotEqual(private, copilot_home)
        self.assertEqual(json.loads((private / "settings.json").read_text()), {"model": "selected-model"})
        self.assertNotIn("--model", inv.argv)

    def test_copilot_requires_manual_for_repository_routing_at_preflight_and_dispatch(self):
        project = self.work / "project"
        nested = project / "sub"
        nested.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(project)], check=True)
        settings = project / ".github/copilot"
        settings.mkdir(parents=True)
        adapter = clients.ADAPTERS["copilot"]
        env = {"HOME": str(self.work), "COPILOT_OFFLINE": "true",
               "COPILOT_PROVIDER_BASE_URL": "http://127.0.0.1:1/v1"}
        with chdir(nested), patch.dict(os.environ, env, clear=True), \
                patch.object(clients, "_COPILOT_POLICY_DIR", self.policy), \
                patch.object(clients, "_inventory", return_value={"mcpServers": {}}) as inventory:
            (settings / "settings.json").write_text('// project settings\n{"ide":{"autoConnect":false}}',
                                                   encoding="utf-8-sig")
            adapter.check_automatic(self.work)
            for name in ("settings.json", "settings.local.json"):
                for key in ("model", "modelProviderId"):
                    with self.subTest(file=name, key=key):
                        path = settings / name
                        path.write_text(json.dumps({key: "private-selection"}))
                        with self.assertRaisesRegex(ParticipantError, "--manual copilot"):
                            adapter.check_automatic(self.work)
                        with self.assertRaisesRegex(ParticipantError, "--manual copilot"):
                            adapter.prepare(self.packet, self.work)
                        path.unlink()
            self.assertEqual(inventory.call_count, 1)  # Only successful preflights inspect MCP.

    def test_copilot_checks_launch_directory_settings_outside_git(self):
        project = self.work / "project"
        settings = project / ".github/copilot/settings.local.json"
        settings.parent.mkdir(parents=True)
        env = {"HOME": str(self.work), "COPILOT_OFFLINE": "true",
               "COPILOT_PROVIDER_BASE_URL": "http://127.0.0.1:1/v1"}
        with chdir(project), patch.dict(os.environ, env, clear=True), \
                patch.object(clients, "_COPILOT_POLICY_DIR", self.policy):
            for value in ('{"modelProviderId":"work"}', '{'):
                settings.write_text(value)
                with self.subTest(value=value), self.assertRaisesRegex(ParticipantError, "--manual copilot"):
                    clients.ADAPTERS["copilot"].check_automatic(self.work)

    def test_copilot_honors_git_discovery_ceiling_for_local_provider(self):
        repo = self.work / "checkout"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        nested = repo / "sub"
        local = nested / ".github/copilot/settings.local.json"
        local.parent.mkdir(parents=True)
        local.write_text('{"modelProviderId":"private"}')
        env = {"HOME": str(self.work), "COPILOT_OFFLINE": "true",
               "COPILOT_PROVIDER_BASE_URL": "http://127.0.0.1:1/v1"}
        adapter = clients.ADAPTERS["copilot"]
        with chdir(nested), patch.dict(os.environ, env, clear=True), \
                patch.object(clients, "_COPILOT_POLICY_DIR", self.policy), \
                patch.object(clients, "_inventory", return_value={"mcpServers": {}}) as inventory:
            adapter.check_automatic(self.work)
            with patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(repo)}):
                with self.assertRaisesRegex(ParticipantError, "--manual copilot"):
                    adapter.check_automatic(self.work)
                with self.assertRaisesRegex(ParticipantError, "--manual copilot"):
                    adapter.prepare(self.packet, self.work)
                local.unlink()
                outer = repo / ".github/copilot/settings.json"
                outer.parent.mkdir(parents=True)
                outer.write_text('{"model":"outside-boundary"}')
                adapter.check_automatic(self.work)
            self.assertEqual(inventory.call_count, 2)  # Only successful preflights inspect MCP.

    def test_copilot_checks_the_linked_worktree_routing_not_the_primary_checkout(self):
        project = self.work / "main"
        linked = self.work / "linked"
        subprocess.run(["git", "init", "-q", str(project)], check=True)
        subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid",
                        "-c", "commit.gpgSign=false", "commit", "--allow-empty", "-qm", "init"], cwd=project, check=True)
        subprocess.run(["git", "worktree", "add", "--detach", "-q", str(linked)], cwd=project, check=True)
        primary = project / ".github/copilot/settings.json"
        primary.parent.mkdir(parents=True)
        primary.write_text('{"modelProviderId":"main"}')
        nested = linked / "sub"
        nested.mkdir()
        with chdir(nested):
            clients._copilot_project_routing()
            local = linked / ".github/copilot/settings.local.json"
            local.parent.mkdir(parents=True)
            local.write_text('{"modelProviderId":"linked"}')
            with self.assertRaisesRegex(ParticipantError, "--manual copilot"):
                clients._copilot_project_routing()

    def test_copilot_rechecks_device_policy_before_dispatch(self):
        adapter = clients.ADAPTERS["copilot"]
        env = {"HOME": str(self.work), "COPILOT_HOME": str(self.config), "COPILOT_OFFLINE": "true",
               "COPILOT_PROVIDER_BASE_URL": "http://127.0.0.1:1/v1"}
        with patch.dict(os.environ, env, clear=True), patch.object(clients, "_COPILOT_POLICY_DIR", self.policy), \
                patch.object(clients, "_inventory", return_value={"mcpServers": {}}) as inventory:
            self.policy.mkdir()
            hooks = self.policy / "policy.d"
            hooks.mkdir()
            adapter.check_automatic(self.work)
            for path in (hooks / "machine.json", self.policy / "managed-settings.json"):
                with self.subTest(path=path):
                    path.write_text("{}")
                    with self.assertRaisesRegex(ParticipantError, "--manual copilot"):
                        adapter.prepare(self.packet, self.work)
                    with self.assertRaisesRegex(ParticipantError, "--manual copilot"):
                        adapter.check_automatic(self.work)
                    path.unlink()
            self.assertEqual(inventory.call_count, 1)  # Only successful preflights inspect MCP.
            def policy_changed(*_):
                (hooks / "new-policy.json").touch()
                return {"mcpServers": {}}

            inventory.side_effect = policy_changed
            with self.assertRaisesRegex(ParticipantError, "--manual copilot"):
                adapter.prepare(self.packet, self.work)

    def test_copilot_disables_inherited_telemetry_for_probes_inventory_and_turns(self):
        adapter = clients.ADAPTERS["copilot"]
        exporter = "http://127.0.0.1:4318"
        env = {"HOME": str(self.work), "COPILOT_OFFLINE": "true",
               "COPILOT_PROVIDER_BASE_URL": "http://127.0.0.1:1/v1", "COPILOT_MODEL": "selected",
               "OTEL_EXPORTER_OTLP_ENDPOINT": exporter, "COPILOT_OTEL_ENABLED": "true",
               "COPILOT_OTEL_FILE_EXPORTER_PATH": str(self.work / "trace.jsonl"),
               "OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT": "SPAN_ONLY", "OTEL_SDK_DISABLED": "false"}
        with patch.dict(os.environ, env, clear=True), patch.object(clients, "_COPILOT_POLICY_DIR", self.policy), \
                patch.object(clients, "_inventory", return_value={"mcpServers": {}}) as inventory:
            inv = adapter.prepare(self.packet, self.work)
            for overrides in (adapter.probe_env(self.work), inventory.call_args.args[2], inv.env):
                child = os.environ | overrides
                self.assertEqual(child["COPILOT_OTEL_ENABLED"], "false")
                self.assertEqual(child["OTEL_SDK_DISABLED"], "true")
                self.assertEqual(child["COPILOT_OTEL_FILE_EXPORTER_PATH"], "")
                self.assertEqual(child["OTEL_EXPORTER_OTLP_ENDPOINT"], "")
                self.assertEqual(child["OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT"], "NO_CONTENT")
                self.assertEqual(child["COPILOT_PROVIDER_BASE_URL"], env["COPILOT_PROVIDER_BASE_URL"])
            self.assertEqual(os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"], exporter)

    def test_copilot_rejects_unverified_account_policy_and_executable_auth(self):
        adapter = clients.ADAPTERS["copilot"]
        env = {"HOME": str(self.work), "COPILOT_HOME": str(self.config), "COPILOT_OFFLINE": "true",
               "COPILOT_PROVIDER_BASE_URL": "http://127.0.0.1:1/v1"}
        self.config.mkdir()
        with patch.dict(os.environ, env, clear=True), patch.object(clients, "_COPILOT_POLICY_DIR", self.policy), \
                patch.object(clients, "execute") as execute:
            for override in ({"COPILOT_OFFLINE": ""}, {"COPILOT_CLI_POLICY_HELPER": "/helper"},
                             {"COPILOT_MANAGED_SETTINGS_CACHE": "/policy"},
                             {"GH_TOKEN": "account-token"},
                             {"COPILOT_PROVIDER_API_KEY_COMMAND": "credential program"}):
                with self.subTest(override=override), patch.dict(os.environ, override):
                    with self.assertRaisesRegex(ParticipantError, "--manual copilot"):
                        adapter.check_automatic(self.work)
                    with self.assertRaisesRegex(ParticipantError, "--manual copilot"):
                        adapter.prepare(self.packet, self.work)
            cache = self.work / ".cache/copilot/managed-settings"
            cache.mkdir(parents=True)
            (cache / "policy.json").touch()
            with self.assertRaisesRegex(ParticipantError, "--manual copilot"):
                adapter.check_automatic(self.work)
            (cache / "policy.json").unlink()
            cache.rmdir()
            for state in ({"loggedInUsers": [{"login": "example"}]}, {"last_logged_in_user": "example"},
                          {"managedSettings": {"value": "secret"}}):
                (self.config / "config.json").write_text("// Copilot state\n" + json.dumps(state))
                with self.assertRaisesRegex(ParticipantError, "--manual copilot"):
                    adapter.check_automatic(self.work)
            execute.assert_not_called()

    def test_copilot_keeps_explicit_file_provider_precedence_and_static_credentials(self):
        home = self.work / "interactive"
        home.mkdir()
        registry = {"providers": [{"name": "byok", "baseUrl": "http://127.0.0.1:1/v1", "apiKey": "secret"}],
                    "models": [{"id": "selected", "provider": "byok"}]}
        source = home / "explicit.json"
        source.write_text(json.dumps(registry))
        (home / "settings.json").write_text('{"model":"byok/selected","modelProviderId":"byok"}')
        env = {"HOME": str(self.work), "COPILOT_HOME": str(home), "COPILOT_OFFLINE": "true", "COPILOT_PROVIDERS_CONFIG": str(source),
               "COPILOT_PROVIDER_BASE_URL": "http://127.0.0.1:2/shadowed"}
        with patch.dict(os.environ, env, clear=True), patch.object(clients, "_COPILOT_POLICY_DIR", self.policy), \
                patch.object(clients, "_inventory", return_value={"mcpServers": {}}):
            inv = clients.ADAPTERS["copilot"].prepare(self.packet, self.work)
        isolated = Path(inv.env["COPILOT_PROVIDERS_CONFIG"])
        self.assertEqual(isolated.parent, Path(inv.env["COPILOT_HOME"]))
        self.assertEqual(isolated.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(isolated.read_text()), registry)
        self.assertEqual(set(p.name for p in home.iterdir()), {"explicit.json", "settings.json"})

    def test_copilot_uses_disposable_homes_for_discovery_and_every_dispatch(self):
        self.enterContext(chdir(self.work))
        home = self.work / "interactive"
        home.mkdir()
        (home / "session-store.db").write_bytes(b"previous sessions")
        binary = self.work / "copilot"
        flags = " ".join(clients.ADAPTERS["copilot"].required_flags)
        binary.write_text("#!/usr/bin/python3\nimport json, os, sys\nfrom pathlib import Path\n"
                          "p=Path(os.environ['COPILOT_HOME'])\np.mkdir(exist_ok=True)\n"
                          "with open(os.environ['TEST_PATHS'], 'a') as f: print(p, file=f)\n"
                          "(p/'session-store.db').write_bytes(b'native session index')\n"
                          "if '--version' in sys.argv: print('Copilot 1.0.117')\n"
                          f"elif '--help' in sys.argv: print({flags!r})\n"
                          "elif 'mcp' in sys.argv: print(json.dumps({'mcpServers': {}}))\n"
                          "else:\n"
                          " (p/'session-state').mkdir()\n"
                          " (p/'session-state/events.jsonl').write_text(sys.stdin.read())\n"
                          " print(json.dumps({'type':'assistant.message','data':{'content':'answer'}}))\n"
                          " print(json.dumps({'type':'result','exitCode':0}))\n")
        binary.chmod(0o755)
        log = self.work / "paths"
        env = {"HOME": str(self.work), "COPILOT_HOME": str(home), "COPILOT_OFFLINE": "true",
               "COPILOT_PROVIDER_BASE_URL": "http://127.0.0.1:1/v1", "COPILOT_MODEL": "selected",
               "PATH": str(self.work), "TEST_PATHS": str(log)}
        with patch.dict(os.environ, env, clear=True), patch.object(clients, "_COPILOT_POLICY_DIR", self.policy):
            probe = council_transport.probe("copilot")
            self.assertTrue(probe["automatic"], probe)
            for attempt in ("first", "second"):
                self.assertEqual(council_transport.run_participant("copilot", self.packet, self.work / attempt), "answer")
        private = set(log.read_text().splitlines())
        self.assertEqual(len(private), 4)  # Version/help, preflight, and the two turns.
        self.assertTrue(all(not Path(p).exists() for p in private))
        self.assertEqual(list(home.iterdir()), [home / "session-store.db"])
        self.assertEqual((home / "session-store.db").read_bytes(), b"previous sessions")

    def test_inventory_rejects_errors_without_disclosing_server_secrets(self):
        def invalid(argv, work, env, data, stdout, stderr, timeout):
            stdout.write(b"private fixture password")
            return 0
        with patch.object(clients, "execute", side_effect=invalid):
            with self.assertRaisesRegex(ParticipantError, "invalid MCP inventory") as exc:
                clients._inventory(["test-cli"], self.work)
        self.assertNotIn("private fixture password", str(exc.exception))

    def test_decoders_take_only_a_final_successful_answer(self):
        codex = dict(type="item.completed", item={"type": "agent_message", "text": "vote"})
        copilot = dict(type="assistant.message", data={"content": "vote"})
        claude = dict(type="result", subtype="success", is_error=False, result="vote")
        fixtures = {
            "codex": ([dict(type="item.completed", item={"type": "error", "message": "nonfatal"}),
                       codex, {"type": "turn.completed"}],
                      [[codex], [codex, {"type": "turn.failed"}], [dict(type="item.completed", item=None)]]),
            "copilot": ([copilot, dict(type="result", exitCode=0)],
                        [[copilot], [copilot, dict(type="result", exitCode=1)],
                         [copilot, dict(type="session.error"), dict(type="result", exitCode=0)],
                         [dict(type="assistant.message", data=None)]]),
            "claude": ([claude], [[dict(claude, is_error=True)], [dict(claude, subtype="error")],
                                  [dict(claude, result="")]]),
        }
        for name, (success, invalid) in fixtures.items():
            decode = clients.ADAPTERS[name].decode
            self.assertEqual(decode("\n".join(map(json.dumps, success)), self.work), "vote")
            for records in invalid:
                with self.subTest(name=name, records=records), self.assertRaises(ValueError):
                    decode("\n".join(map(json.dumps, records)), self.work)

    def test_cursor_requires_manual_exchange(self):
        cursor = clients.ADAPTERS["cursor"]
        self.assertEqual(cursor.binary, "agent")
        self.assertIsNone(cursor.prepare)
        self.assertIn("--mode ask", cursor.manual_reason)
        self.assertIn("subagentStart", cursor.manual_reason)


if __name__ == "__main__":
    unittest.main()
