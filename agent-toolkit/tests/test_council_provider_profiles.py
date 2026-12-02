from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import council_other as clients


class ProviderProfiles(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "user"
        self.work = self.root / "work"
        self.home.mkdir()
        self.work.mkdir()
        self.project = self.root / "project"
        self.project.mkdir()
        self.enterContext(chdir(self.project))
        env = patch.dict(os.environ, {"HOME": str(self.home)}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def write(self, relative, content):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    def check(self, config, binary="opencode", *, expect_model=None):
        check = self.work / str(len(list(self.work.iterdir())))
        check.mkdir()
        def storage(cli, args, work, env):
            if args == ["db", "path"]:
                return env[cli.upper() + "_DB"]
            return "Credentials " + str(Path(env["XDG_DATA_HOME"]) / cli / "auth.json")

        def inspect(cli, args, work, env):
            if args == ["config"]:
                return config
            model = json.loads(env[cli.upper() + "_CONFIG_CONTENT"])["agent"][args[1]].get("model", "")
            if expect_model is not None:
                self.assertEqual(model, expect_model)
            provider, _, model_id = model.partition("/")
            return {"name": args[1], "mode": "primary",
                    "model": {"providerID": provider, "modelID": model_id},
                    "tools": {"task": False, "bash": False, "edit": False},
                    "permission": [{"permission": "*", "action": "deny", "pattern": "*"}]}

        with patch.object(clients, "native_output", side_effect=storage), \
                patch.object(clients, "inspect_native", side_effect=inspect):
            clients.ADAPTERS[binary].check_automatic(check)

    def test_static_aws_files_and_session_refresh_keep_their_original_locations(self):
        config = self.write(".aws/config", "[profile selected]\nregion=us-west-2\n")
        shared = self.write("alternative/credentials", "[selected]\naws_access_key_id=fixture\n")
        token = self.write(".aws/sso/cache/session.json", "{}")
        os.environ.update(AWS_PROFILE="selected", AWS_SHARED_CREDENTIALS_FILE=str(shared))
        for binary in ("kilo", "opencode"):
            work = self.work / binary
            work.mkdir()
            env = clients.family_probe_env(binary, work)
            clients.prepare_provider_profiles(binary, {"model": "amazon-bedrock/test"}, env)
            self.assertEqual(env["AWS_CONFIG_FILE"], str(config))
            self.assertEqual(env["AWS_SHARED_CREDENTIALS_FILE"], str(shared))
            self.assertNotIn("AWS_PROFILE", env)
            self.assertTrue((Path(env["HOME"]) / ".aws/sso/cache/session.json").samefile(token))
        self.check({"model": "amazon-bedrock/test"})

    def test_external_aws_helper_is_checked_only_for_active_profile_chain(self):
        self.write(".aws/config", "[profile role]\nsource_profile=legacy\n"
                   "[profile legacy]\ncredential_process=home-dependent-helper\n")
        self.write(".aws/credentials", "[static]\naws_access_key_id=fixture\n")
        os.environ["AWS_PROFILE"] = "role"
        with self.assertRaisesRegex(clients.ParticipantError, "AWS credential source"):
            self.check({"model": "amazon-bedrock/example"})
        self.check({"model": "openai/model"})
        self.check({"model": "amazon-bedrock/example",
                    "provider": {"amazon-bedrock": {"options": {"profile": "static"}}}})

    def test_staged_aws_ini_paths_use_only_the_sdk_home_shorthand(self):
        current = {"model": "amazon-bedrock/example"}
        for binary in ("opencode", "kilo"):
            for variable in ("AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE"):
                for value, source in (("~root/file", self.project / "~root/file"), ("~", self.project / "~"),
                                      ("~/store/file", self.home / "store/file"),
                                      ("~//store/file", self.home / "store/file")):
                    with self.subTest(binary=binary, variable=variable, value=value), \
                            patch.dict(os.environ, {variable: value, "AWS_PROFILE": "chosen"}):
                        source.parent.mkdir(parents=True, exist_ok=True)
                        section = "[profile chosen]" if variable == "AWS_CONFIG_FILE" else "[chosen]"
                        source.write_text(section + "\ncredential_process=/fixture/helper\n")
                        env = {"HOME": str(self.work)}
                        with self.assertRaisesRegex(clients.ParticipantError, "AWS credential source.*--manual"):
                            clients.prepare_provider_profiles(binary, current, env)
                        self.assertEqual(Path(env[variable]), source)
                        source.write_text(section + "\naws_access_key_id=fixture\naws_secret_access_key=test\n")
                        clients.prepare_provider_profiles(binary, current, env)
                        self.assertTrue(Path(env[variable]).samefile(source))

    def test_model_sdk_controls_bedrock_staging_and_selected_profile(self):
        config = self.write(".aws/config", "[profile selected]\nsource_profile=old\n"
                            "[profile old]\ncredential_process=/fixture/credential-helper\n")
        credentials = self.write(".aws/credentials", "[static]\naws_access_key_id=fixture\naws_secret_access_key=test\n")
        os.environ["AWS_PROFILE"] = "static"
        aws_sdk = "@ai-sdk/amazon-bedrock"
        other_sdk = "@ai-sdk/openai-compatible"
        for binary in ("opencode", "kilo"):
            for provider_name in ("alias", "amazon-bedrock"):
                def inspect(model, provider_sdk, model_sdk, options, env):
                    provider = {"npm": provider_sdk, "options": options,
                                "models": {"target": {"provider": {"npm": model_sdk}}, "sibling": {}}}
                    current = {"model": provider_name + "/" + model, "provider": {provider_name: provider}}
                    clients.prepare_provider_profiles(binary, current, env)

                for model, provider_sdk, sdk, active in (("target", other_sdk, aws_sdk, True),
                        ("sibling", other_sdk, aws_sdk, False), ("target", aws_sdk, other_sdk, False),
                        ("target", other_sdk, aws_sdk + "/mantle", True)):
                    with self.subTest(binary=binary, provider=provider_name, model=model, sdk=sdk):
                        env = {"HOME": str(self.work)}
                        if active and provider_name == "alias":
                            with self.assertRaisesRegex(clients.ParticipantError, "Bedrock SDK.*--manual"):
                                inspect(model, provider_sdk, sdk, {"profile": "static"}, env)
                        else:
                            inspect(model, provider_sdk, sdk, {"profile": "static"}, env)
                        if active:
                            self.assertEqual(env["AWS_CONFIG_FILE"], str(config))
                            self.assertEqual(env["AWS_SHARED_CREDENTIALS_FILE"], str(credentials))
                            with self.assertRaisesRegex(clients.ParticipantError, "AWS credential source.*--manual"):
                                inspect(model, provider_sdk, sdk, {"profile": "selected"}, env)
                            inspect(model, provider_sdk, sdk, {"profile": "selected", "apiKey": "fixture"}, env)
                        else:
                            inspect(model, provider_sdk, sdk, {"profile": "selected"}, env)
                            self.assertEqual(env, {"HOME": str(self.work)})
                if provider_name == "alias":
                    inspect("target", other_sdk, aws_sdk, {"profile": "selected", "accessKeyId": "fixture",
                                                         "secretAccessKey": "fixture"}, {"HOME": str(self.work)})

    def test_implicit_model_with_bedrock_sibling_checks_the_private_native_selection(self):
        self.write(".aws/config", "[default]\nweb_identity_token_file=project/identity\n")
        provider = {"npm": "@ai-sdk/openai-compatible", "models": {
            "ordinary": {}, "aws": {"provider": {"npm": "@ai-sdk/amazon-bedrock"}}}}
        for binary in ("opencode", "kilo"):
            for selected in ("ordinary", "aws"):
                with patch.object(clients, "family_default_model", return_value=("alias", selected)):
                    env = {"HOME": str(self.work)}
                    current = {"provider": {"alias": provider}}
                    if selected == "ordinary":
                        self.assertEqual(clients.prepare_provider_profiles(binary, current, env, self.work), "alias/ordinary")
                    else:
                        with self.assertRaisesRegex(clients.ParticipantError, "AWS credential source"):
                            clients.prepare_provider_profiles(binary, current, env, self.work)

    def test_canonical_bedrock_requires_a_native_chain_signal_or_direct_signer(self):
        self.write(".aws/credentials", "[default]\naws_access_key_id=fixture\naws_secret_access_key=test\n")
        for binary in ("opencode", "kilo"):
            for options, usable in (({}, False), ({"region": "us-east-1"}, False), ({"profile": "default"}, True),
                                    ({"accessKeyId": "inline", "secretAccessKey": "test"}, True)):
                model = {"provider": {"npm": "@ai-sdk/amazon-bedrock"}}
                config = {"model": "amazon-bedrock/aws", "provider": {"amazon-bedrock": {
                    "options": options, "models": {"aws": model}}}}
                env = {"HOME": str(self.work)}
                if usable:
                    clients.prepare_provider_profiles(binary, config, env)
                else:
                    with self.assertRaisesRegex(clients.ParticipantError, "Bedrock SDK.*--manual"):
                        clients.prepare_provider_profiles(binary, config, env)

    def test_effective_aws_profile_fields_and_source_chain_precedence(self):
        config = self.write(".aws/config", """
[profile chosen]
credential_process=/fixture/helper
[profile partial]
aws_access_key_id=file-id
credential_process=/fixture/helper
[profile role]
role_arn=role
source_profile=chosen
[profile other]
role_arn=role
source_profile=partial
[profile self-with-static]
role_arn=role
source_profile=partial
[profile nested]
role_arn=role
source_profile=self-with-static
[profile inline-keys]
credential_process=/fixture/helper
services=
  aws_access_key_id=nested
  aws_secret_access_key=nested
""")
        keys = "aws_access_key_id=fixture\naws_secret_access_key=test\n"
        shared = self.write(".aws/credentials", "[chosen]\n" + keys + "[self-with-static]\n" + keys)
        self.assertEqual(clients.cwd_dependent_aws_profiles([config, shared]),
                         {"partial", "other", "self-with-static", "inline-keys"})
        with shared.open("a") as stream:
            stream.write("[partial]\naws_secret_access_key=test\n")
        self.assertEqual(clients.cwd_dependent_aws_profiles([config, shared]), {"inline-keys"})
        shared.unlink()
        self.assertEqual(clients.cwd_dependent_aws_profiles([config, shared]),
                         {"chosen", "partial", "role", "other", "self-with-static", "nested", "inline-keys"})

    def test_vertex_reuses_adc_only_for_vertex(self):
        well_known = ".config/gcloud/application_default_credentials.json"
        adc = self.write(well_known, "{}")

        def prepare(binary, model):
            with tempfile.TemporaryDirectory() as private:
                env = {"HOME": private}
                target = Path(private) / well_known
                for _ in range(2):
                    clients.prepare_provider_profiles(binary, {"model": model}, env)
                    self.assertEqual(env, {"HOME": private})
                    if model.startswith("google-vertex/"):
                        self.assertTrue(target.samefile(adc))
                    else:
                        self.assertFalse(target.exists())

        with ThreadPoolExecutor() as pool:
            jobs = [pool.submit(prepare, binary, model) for binary in ("opencode", "kilo")
                    for model in ("google-vertex/example", "openai/example")]
            for job in jobs:
                job.result()

    def test_vertex_resolves_each_explicit_adc_before_changing_cwd(self):
        upper = "GOOGLE_APPLICATION_CREDENTIALS"
        lower = upper.lower()
        self.write(".config/gcloud/application_default_credentials.json", '{"project_id":"default"}')
        for name in ("upper", "lower"):
            (self.project / name).write_text(json.dumps({"project_id": name}))
        for binary in ("opencode", "kilo"):
            for variables, expected in (({lower: "lower"}, "lower"), ({upper: "", lower: "lower"}, "lower"),
                                        ({upper: "upper"}, "upper"), ({upper: "upper", lower: "lower"}, "upper"),
                                        ({lower: str(self.project / "lower")}, "lower")):
                with self.subTest(binary=binary, variables=variables), patch.dict(os.environ, variables):
                    env = {"HOME": str(self.work)}
                    clients.prepare_provider_profiles(binary, {"model": "google-vertex/example"}, env)
                    effective = os.environ | env
                    self.assertEqual({key for key in (upper, lower) if key in effective}, variables.keys())
                    self.assertFalse((self.work / ".config/gcloud/application_default_credentials.json").exists())
                    with chdir(self.work):
                        self.assertEqual(json.loads(Path(effective.get(upper) or effective[lower]).read_bytes())["project_id"], expected)

    def test_active_vertex_credentials_follow_sdk_options_and_express_key(self):
        relative = {"type": "external_account", "credential_source": {"file": "project-token"}}
        nested = {"type": "impersonated_service_account", "source_credentials": relative}
        adc = self.write(".config/gcloud/application_default_credentials.json", json.dumps(nested))
        fixed = self.write("credentials/stable.json", '{"type":"authorized_user"}')
        for binary in ("opencode", "kilo"):
            def inspect(name="google-vertex", options=None, model="gemini", provider=None):
                config = {"model": f"{name}/{model}", "provider": {name: {"options": options or {}, **(provider or {})}}}
                env = {"HOME": str(self.work)}
                clients.prepare_provider_profiles(binary, config, env)
                return env

            with self.subTest(binary=binary):
                for override in ({}, {"google_application_credentials": str(adc)},
                                 {"GOOGLE_APPLICATION_CREDENTIALS": os.path.relpath(adc, self.project)}):
                    with patch.dict(os.environ, override), self.assertRaisesRegex(clients.ParticipantError, "subject token"):
                        inspect()
                self.assertNotIn("GOOGLE_APPLICATION_CREDENTIALS", inspect("openai"))
                self.assertNotIn("GOOGLE_APPLICATION_CREDENTIALS", inspect("unused-vertex-name"))
                self.assertNotIn("GOOGLE_APPLICATION_CREDENTIALS", inspect(options={"apiKey": "fixture"}))
                with patch.dict(os.environ, GOOGLE_VERTEX_API_KEY="fixture"):
                    inspect("alias", provider={"npm": "@ai-sdk/google-vertex"})
                    with self.assertRaisesRegex(clients.ParticipantError, "subject token"):
                        inspect("google-vertex-anthropic")
                for key in ("keyFile", "keyFilename"):
                    inspect(options={"googleAuthOptions": {key: str(fixed)}})
                    for unsafe in ({"credentials": nested}, {key: str(adc)}, {key: "relative.json"}):
                        with self.subTest(unsafe=unsafe), self.assertRaisesRegex(clients.ParticipantError, "--manual " + binary):
                            inspect(options={"googleAuthOptions": unsafe})
                inline = {"type": "authorized_user", "client_id": "fixture"}
                inspect(options={"googleAuthOptions": {"credentials": inline, "keyFile": str(adc)}})
                auth = self.write(f".local/share/{binary}/auth.json", json.dumps({"google-vertex": {"type": "api", "key": "fixture"}}))
                inspect()
                with self.assertRaisesRegex(clients.ParticipantError, "subject token"):
                    inspect(model="claude-sonnet-4-6@default")
                auth.unlink()

    def test_well_known_executable_is_checked_only_when_the_inventory_can_select_vertex(self):
        location = ".config/gcloud/application_default_credentials.json"
        source = {"executable": {"command": "/fixture/helper --profile account", "output_file": "cached.json"}}
        account = {"type": "external_account", "credential_source": source}
        adc = self.write(location, json.dumps(account))
        for binary in ("opencode", "kilo"):
            for recent in ([], [{"providerID": "removed", "modelID": "missing"}]):
                with self.subTest(binary=binary, recent=recent), tempfile.TemporaryDirectory() as tmp:
                    work = Path(tmp)
                    env = clients.family_probe_env(binary, work)
                    state = Path(env["XDG_STATE_HOME"]) / binary
                    state.mkdir(parents=True)
                    (state / "model.json").write_text(json.dumps({"recent": recent}))

                    def selected(cli, config, overrides, cwd):
                        self.assertEqual((cli, config, cwd), (binary, {}, work))
                        self.assertTrue((Path(overrides["HOME"]) / location).samefile(adc))
                        self.assertNotIn("GOOGLE_APPLICATION_CREDENTIALS", overrides)
                        self.assertNotIn("google_application_credentials", overrides)
                        return "opencode", "big-pickle"

                    with patch.object(clients, "family_default_model", side_effect=selected):
                        self.assertEqual(clients.prepare_provider_profiles(binary, {}, env, work), "opencode/big-pickle")
                    with patch.object(clients, "family_default_model", return_value=("google-vertex", "gemini")), \
                            self.assertRaisesRegex(clients.ParticipantError, "executable.*--manual " + binary):
                        clients.prepare_provider_profiles(binary, {}, env, work)
                    config = {"model": "google-vertex/gemini", "provider": {
                        "google-vertex": {"options": {"googleAuthOptions": {"credentials": account}}}}}
                    with self.assertRaisesRegex(clients.ParticipantError, "executable.*--manual " + binary):
                        clients.prepare_provider_profiles(binary, config, env, work)
                    with patch.dict(os.environ, GOOGLE_VERTEX_API_KEY="express"):
                        clients.prepare_provider_profiles(binary, config, env, work)

    def test_google_client_options_override_only_a_direct_external_account(self):
        safe = {"file": str(self.project / "subject")}
        helper = {"executable": {"command": "/fixture/helper", "output_file": "cache.json"}}
        location = ".config/gcloud/application_default_credentials.json"
        for binary in ("opencode", "kilo"):
            for source, override, impersonated, blocked in (
                    (safe, helper, False, True), (helper, safe, False, False),
                    (safe, helper, True, False), (helper, safe, True, True)):
                account = {"type": "external_account", "credential_source": source}
                if impersonated:
                    account = {"type": "impersonated_service_account", "source_credentials": account}
                adc = self.write(location, json.dumps(account))
                for selection in ({}, {"credentials": account}, {"keyFilename": str(adc)}):
                    with self.subTest(binary=binary, selection=selection, impersonated=impersonated):
                        options = {"googleAuthOptions": selection | {"clientOptions": {"credential_source": override}}}
                        config = {"model": "google-vertex/gemini", "provider": {"google-vertex": {"options": options}}}
                        if blocked:
                            with self.assertRaisesRegex(clients.ParticipantError, "executable.*--manual " + binary):
                                clients.prepare_provider_profiles(binary, config, {"HOME": str(self.work)})
                        else:
                            clients.prepare_provider_profiles(binary, config, {"HOME": str(self.work)})

    def test_native_default_model_requires_a_matching_private_debug_record(self):
        current = {"mcp": {"personal": {"enabled": True}}}
        with sqlite3.connect(self.work / "db") as db:
            db.execute("CREATE TABLE message(data TEXT)")
            for binary, expected in (("opencode", ("opencode", "big-pickle")), ("kilo", ("google-vertex", "gemini"))):
                prefix = binary.upper()
                env = {prefix + "_DB": str(self.work / "db"), prefix + "_CONFIG_CONTENT": "{}"}

                def debug(cli, args, work, overrides):
                    name = args[1]
                    config = json.loads(overrides[prefix + "_CONFIG_CONTENT"])
                    self.assertEqual((cli, args[:4], work), (binary, ["agent", name, "--tool", "invalid"], self.work))
                    self.assertEqual(config["agent"][name]["permission"], {"*": "deny", "invalid": "allow"})
                    self.assertEqual(config["mcp"]["personal"], {"enabled": False})
                    self.assertEqual(config["share"], "disabled")
                    record = {"role": "assistant", "mode": "debug", "cost": 0, "agent": name,
                              "providerID": expected[0], "modelID": expected[1]}
                    db.execute("INSERT INTO message VALUES(?)", (json.dumps(record),))
                    db.commit()
                    return {"tool": "invalid", "input": {"error": name}}

                with patch.object(clients, "inspect_native", side_effect=debug):
                    self.assertEqual(clients.family_default_model(binary, current, env, self.work), expected)
                with patch.object(clients, "inspect_native", side_effect=lambda cli, a, *args:
                                  {"tool": "invalid", "input": {"error": a[1]}}):
                    with self.assertRaisesRegex(clients.ParticipantError, "default model.*--manual " + binary):
                        clients.family_default_model(binary, current, env, self.work)

    def test_recent_vertex_uses_the_first_available_model_from_the_private_snapshot(self):
        adc = self.write(".config/gcloud/application_default_credentials.json", json.dumps({
            "type": "external_account", "credential_source": {"file": "relative-subject"}}))
        config = {"enabled_providers": ["fixture"], "provider": {"fixture": {
            "npm": "@ai-sdk/google-vertex", "options": {"apiKey": "fixture"},
            "models": {"gemini": {}, "claude": {"provider": {"npm": "@ai-sdk/google-vertex/anthropic"}}}
        }}}
        for binary in ("opencode", "kilo"):
            for names, inventory, blocked in (
                (["gemini", "claude"], ["gemini", "claude"], False),
                (["missing", "gemini"], ["gemini", "claude"], False),
                (["missing", "claude", "gemini"], ["gemini", "claude"], True),
                (["missing"], ["gemini"], False),
                (["missing"], ["claude"], True),
            ):
                with self.subTest(binary=binary, names=names, inventory=inventory), tempfile.TemporaryDirectory() as tmp:
                    work = Path(tmp)
                    env = clients.family_probe_env(binary, work)
                    state = Path(env["XDG_STATE_HOME"]) / binary
                    state.mkdir(parents=True)
                    (state / "model.json").write_text(json.dumps({"recent": [
                        {"providerID": "fixture", "modelID": n} for n in names]}))
                    # The interactive client changed selection after this turn copied its state.
                    self.write(f".local/state/{binary}/model.json", '{"recent":[{"providerID":"other","modelID":"other"}]}')
                    def resolve(cli, current, overrides, cwd):
                        copied = clients.family_recent_models(cli, Path(overrides["XDG_STATE_HOME"]))
                        return next((entry for entry in copied if entry[1] in inventory), ("fixture", inventory[0]))

                    with patch.object(clients, "family_default_model", side_effect=resolve) as native:
                        if blocked:
                            with self.assertRaisesRegex(clients.ParticipantError, "subject token"):
                                clients.prepare_provider_profiles(binary, config, env, work)
                        else:
                            clients.prepare_provider_profiles(binary, config, env, work)
                        native.assert_called_once_with(binary, config, env, work)
                        self.assertNotIn("GOOGLE_APPLICATION_CREDENTIALS", env)
                        self.assertTrue((Path(env["HOME"]) / ".config/gcloud/application_default_credentials.json").samefile(adc))

    def test_project_configs_require_manual_before_inspection_and_before_each_turn(self):
        nested = self.project / "nested"
        nested.mkdir()
        for binary, paths in (("opencode", ("opencode.json", ".opencode/agents/build.md")),
                              ("kilo", ("kilo.jsonc", "opencode.jsonc", ".kilo/kilo.json",
                                        ".kilocode/agents/code.md"))):
            for index, name in enumerate(paths):
                source = self.project / name
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_text("project-only input")
                with self.subTest(binary=binary, source=name), chdir(nested), \
                        patch.object(clients, "native_output") as native:
                    work = self.work / (binary + str(index))
                    work.mkdir()
                    adapter = clients.ADAPTERS[binary]
                    with self.assertRaisesRegex(clients.ParticipantError, "--manual " + binary):
                        adapter.check_automatic(work)
                    with self.assertRaisesRegex(clients.ParticipantError, "--manual " + binary):
                        adapter.prepare("packet", work)
                    native.assert_not_called()
                source.unlink()
                while source.parent != self.project:
                    source = source.parent
                    source.rmdir()
            with patch.dict(os.environ, {binary.upper() + "_DISABLE_PROJECT_CONFIG": "TRUE"}):
                (self.project / "opencode.json").touch()
                self.check({}, binary)
                (self.project / "opencode.json").unlink()

    def test_native_git_boundaries_and_kilo_primary_worktree(self):
        def git(*args):
            subprocess.run(["git", *args], check=True, capture_output=True)

        git("init", "--quiet")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "--allow-empty", "-m", "fixture")
        linked = self.root / "linked checkout"
        git("worktree", "add", "--detach", str(linked))
        nested = linked / "nested"
        nested.mkdir()
        (self.root / "opencode.json").touch()  # Above both native worktree boundaries.
        with chdir(nested):
            self.check({}, "opencode")
            self.check({}, "kilo")
            hidden = self.project / "nested/.kilocode"
            hidden.mkdir(parents=True)
            (hidden / "kilo.json").write_text('{"model":"project/model"}')
            with self.assertRaisesRegex(clients.ParticipantError, "--manual kilo"):
                self.check({}, "kilo")
            self.check({}, "opencode")
            with patch.dict(os.environ, {"GIT_WORK_TREE": str(nested)}):
                with self.assertRaisesRegex(clients.ParticipantError, "--manual opencode"):
                    self.check({}, "opencode")
            with patch.object(clients.subprocess, "run", side_effect=[
                    subprocess.CompletedProcess([], 0, os.fsencode(linked) + b"\n"),
                    subprocess.CompletedProcess([], 1, b"")]):
                with self.assertRaisesRegex(clients.ParticipantError, "--manual kilo"):
                    self.check({}, "kilo")

    def test_existing_azure_or_github_login_cannot_redirect_an_unrelated_or_recent_model(self):
        self.write(".azure/azureProfile.json", "{}")
        self.write(".config/gh/hosts.yml", "example: {}")
        self.check({"model": "openai/example"})
        self.write(".local/state/opencode/model.json", json.dumps({"recent": [
            {"providerID": "azure", "modelID": "from-account"}]}))
        with patch.object(clients, "family_default_model", return_value=("azure", "from-account")), \
                self.assertRaisesRegex(clients.ParticipantError, "Azure CLI"):
            self.check({})
        with self.assertRaisesRegex(clients.ParticipantError, "GitHub CLI"):
            self.check({"model": "github-copilot/example"})
        self.write(".local/share/opencode/auth.json", '{"azure":{"type":"api","key":"fixture"}}')
        with patch.object(clients, "family_default_model", return_value=("azure", "from-account")):
            self.check({}, expect_model="azure/from-account")

    def test_excluded_recent_and_configured_providers_do_not_trigger_account_fallback(self):
        self.write(".azure/azureProfile.json", "{}")
        for binary in ("opencode", "kilo"):
            for recent in (["azure"], ["azure", "openai"]):
                self.write(f".local/state/{binary}/model.json", json.dumps({"recent": [
                    {"providerID": name, "modelID": "recent"} for name in recent]}))
                for available in ({"disabled_providers": ["azure"]}, {"enabled_providers": ["openai"]},
                                  {"enabled_providers": ["azure", "openai"], "disabled_providers": ["azure"]}):
                    with self.subTest(binary=binary, recent=recent, available=available):
                        self.check(available | {"provider": {"azure": {}}}, binary)
                with patch.object(clients, "family_default_model", return_value=("azure", "recent")), \
                        self.assertRaisesRegex(clients.ParticipantError, "Azure CLI"):
                    self.check({"enabled_providers": ["azure"]}, binary)

    def test_unrelated_logins_allow_only_the_verified_native_default(self):
        self.write(".config/gh/hosts.yml", "fixture: {}")
        for cli in ("opencode", "kilo"):
            with self.subTest(cli=cli):
                # A stale Copilot recent may be skipped by native model resolution.
                self.write(f".local/state/{cli}/model.json", json.dumps({"recent": [
                    {"providerID": "github-copilot", "modelID": "gone"}]}))
                with patch.object(clients, "family_default_model", return_value=(cli, "org/my/model")) as native:
                    self.check({}, cli, expect_model=cli + "/org/my/model")
                    native.assert_called_once()
                with patch.object(clients, "family_default_model", return_value=("github-copilot", "test")), \
                        self.assertRaisesRegex(clients.ParticipantError, f"GitHub CLI.*--manual {cli}"):
                    self.check({}, cli)

    def test_catalog_selection_survives_a_private_cache_and_work_directory(self):
        for cli in ("opencode", "kilo"):
            for index, (variables, location) in enumerate((
                    ({}, self.home / f".cache/{cli}/models.json"),
                    ({cli.upper() + "_MODELS_PATH": "catalogs/private.json"}, self.project / "catalogs/private.json"),
                    ({cli.upper() + "_MODELS_URL": "https://fixture.invalid"},
                     self.home / f".cache/{cli}/models-6f209a64d63ddee5c652d571a5414d2e0fd01e6d.json"))):
                with self.subTest(cli=cli, location=location), patch.dict(os.environ, variables):
                    work = self.work / f"{cli}-{index}"
                    work.mkdir()
                    location.parent.mkdir(parents=True, exist_ok=True)
                    location.write_text('{"fixture":{}}')
                    env = clients.family_probe_env(cli, work)
                    clients.copy_family_catalog(cli, env, work)
                    copied = Path(env[cli.upper() + "_MODELS_PATH"])
                    self.assertTrue(copied.is_relative_to(work))
                    self.assertFalse(copied.samefile(location))
                    self.assertEqual(copied.read_bytes(), location.read_bytes())


if __name__ == "__main__":
    unittest.main()
