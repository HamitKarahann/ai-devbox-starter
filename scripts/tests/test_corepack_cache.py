import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


HELPER = Path(__file__).resolve().parents[1] / 'merge-corepack-defaults.py'
SPEC = importlib.util.spec_from_file_location('corepack_defaults', HELPER)
corepack_defaults = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(corepack_defaults)


class ReadOnlyCache(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.cache = Path(temporary.name)
        self.bins = {'pnpm': './bin/pnpm.cjs', 'pnpx': './bin/pnpx.cjs'}
        self.pnpm = self.package('pnpm', '10.0.0', self.bins, 'bin/pnpm.cjs')
        (self.pnpm / self.bins['pnpx']).write_text("require('./pnpm.cjs')\n")

    def package(self, name, version, bins, launcher):
        package = self.cache / 'v1' / name / version
        path = package / launcher
        path.parent.mkdir(parents=True)
        path.write_text('// launcher\n')
        (package / '.corepack').write_text(json.dumps({'bin': bins}))
        return package

    def check(self, yarn, expected):
        (self.cache / 'lastKnownGood.json').write_text(json.dumps({'yarn': yarn, 'pnpm': '10.0.0'}))
        self.assert_cache_status('--check-cache', expected)

    def assert_cache_status(self, mode, expected, *, network='1', cache=None):
        result = subprocess.run([sys.executable, str(HELPER), mode, str(cache or self.cache)],
                                env=dict(os.environ, COREPACK_ENABLE_NETWORK=network, COREPACK_DEFAULT_TO_LATEST='1'),
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, expected, result.stderr)
        return result

    def test_zero_byte_launchers_and_bundles_in_a_restored_cache(self):
        yarn = self.package('yarn', '4.9.2', ['yarn'], 'yarn.js')
        pnpm = self.pnpm / self.bins['pnpm']
        pnpx = self.pnpm / self.bins['pnpx']
        delegate = pnpm.with_name('pnpm.mjs')
        pnpm.write_text("import('./pnpm.mjs')\n")
        delegate.write_text("import('../dist/pnpm.mjs')\n")
        bundle = self.pnpm / 'dist/pnpm.mjs'
        bundle.parent.mkdir()
        bundle.write_text('console.log("10.0.0")\n')
        self.check('4.9.2', 0)
        for target in (yarn / 'yarn.js', pnpm, pnpx, delegate, bundle):
            with self.subTest(target=target):
                contents = target.read_bytes()
                target.write_bytes(b'')
                self.assert_cache_status('--check-cache', 1)
                self.assert_cache_status('--check-override', 1)
                target.write_bytes(contents)
                self.assert_cache_status('--check-override', 0, network='0')

    def test_classic_requires_the_first_bundle_node_resolves_to_have_content(self):
        yarn = self.package('yarn', '1.22.22', {'yarn': 'bin/yarn.js'}, 'bin/yarn.js')
        index = yarn / 'lib/cli/index.js'
        index.parent.mkdir(parents=True)
        index.touch()
        self.check('1.22.22', 1)
        index.write_text('module.exports = {}\n')
        self.check('1.22.22', 0)
        (yarn / 'lib/cli.js').touch()  # Node selects this file ahead of the directory's index.
        self.check('1.22.22', 1)
        (yarn / 'lib/cli.js').write_text('module.exports = {}\n')
        self.check('1.22.22', 0)
        (yarn / 'bin/yarn.js').write_bytes(b'')
        self.check('1.22.22', 1)

    def test_cache_io_diagnostic_does_not_disclose_private_paths(self):
        bad_cache = self.cache / 'restore?token=private-query-value'
        bad_cache.touch()
        result = self.assert_cache_status('--check-override', 1, cache=bad_cache / 'cache')
        self.assertIn('cache permissions and metadata', result.stderr)
        self.assertNotIn('private-query-value', result.stderr)

    def test_classic_needs_its_cli_bundle(self):
        package = self.package('yarn', '1.22.22', {'yarn': './bin/yarn.js'}, 'bin/yarn.js')
        self.check('1.22.22+sha512.0123', 1)
        (package / 'lib').mkdir()
        (package / 'lib/cli.js').write_text('// bundle\n')
        self.check('1.22.22+sha512.0123', 0)

    def test_modern_yarn_is_a_single_file(self):
        self.package('yarn', '4.9.2', ['yarn', 'yarnpkg'], 'yarn.js')
        self.check('4.9.2', 0)

    def test_restored_markers_use_configured_bins_only_for_missing_or_null_bin(self):
        modern = self.package('yarn', '4.9.2', ['yarn'], 'yarn.js')
        classic = self.package('yarn', '1.22.22', {}, 'bin/yarn.js')
        (classic / 'lib').mkdir()
        (classic / 'lib/cli.js').write_text('module.exports = {}\n')
        for yarn in (modern, classic):
            marker = yarn / '.corepack'
            for content in ('{}', '{"bin":null}'):
                marker.write_text(content)
                self.check(yarn.name, 0)
            for content in ('{"bin":{}}', '{"bin":[]}', '{"bin":{"yarn":"elsewhere"}}'):
                marker.write_text(content)
                self.check(yarn.name, 1)
            marker.write_text('{}')
            (yarn / ('yarn.js' if yarn == modern else 'lib/cli.js')).unlink()
            self.check(yarn.name, 1)

        (modern / 'yarn.js').write_text('console.log("4.9.2")\n')
        for version, extension in (('5.18.0', 'js'), ('10.0.0', 'cjs'), ('11.0.0-rc.0', 'mjs')):
            with self.subTest(pnpm=version):
                p = self.pnpm if version == '10.0.0' else self.package('pnpm', version, {}, f'bin/pnpm.{extension}')
                (p / '.corepack').write_text('{}')
                (p / f'bin/pnpx.{extension}').write_text(f"import('./pnpm.{extension}')\n")
                (self.cache / 'lastKnownGood.json').write_text(json.dumps({'pnpm': version, 'yarn': modern.name}))
                self.assert_cache_status('--check-override', 0, network='0')
                (p / f'bin/pnpx.{extension}').unlink()
                self.assert_cache_status('--check-override', 1)

    def test_custom_url_has_no_configured_bins_to_inherit(self):
        select = 'https://example.test/yarn.js'
        yarn = self.package('yarn', 'https%3A%2F%2Fexample.test%2Fyarn.js', ['yarn'], 'yarn.js')
        with patch.dict(os.environ, COREPACK_ENABLE_UNSAFE_CUSTOM_URLS='1'):
            self.check(select, 0)
            for content in ('{}', '{"bin":null}'):
                (yarn / '.corepack').write_text(content)
                self.check(select, 1)
                self.assert_cache_status('--check-override', 1)

    def test_custom_yarn_url_uses_native_cache_key_and_js_basename(self):
        selection = 'HTTPS://EXAMPLE.TEST:443/x/../my%20yarn!.js?build=A+B#sha224.' + 'a' * 56
        directory = 'https%3A%2F%2Fexample.test%2Fmy%2520yarn!.js%3Fbuild%3DA%2BB'
        package = self.package('yarn', directory, ['yarn'], 'my%20yarn!.js')
        with patch.dict(os.environ, COREPACK_ENABLE_UNSAFE_CUSTOM_URLS='0'):
            self.check(selection, 1)
            self.assert_cache_status('--check-override', 1)
        with patch.dict(os.environ, COREPACK_ENABLE_UNSAFE_CUSTOM_URLS='1'):
            self.check(selection, 0)
            self.assert_cache_status('--check-override', 0, network='0')
            self.check(selection.split('#')[0], 0)
            self.check(selection.replace('A+B', 'other'), 1)
            self.assert_cache_status('--check-override', 0)  # A new query needs its own download.
            self.check(selection.replace('A+B', 'other').split('#')[0] + '#sha224.bad', 1)
            self.assert_cache_status('--check-override', 1)  # This hash cannot match a SHA-224 digest.
            with patch.dict(os.environ, COREPACK_ON_UNVERIFIED_DOWNLOAD='error'):
                self.check('https://example.test/new.js', 1)
                self.assert_cache_status('--check-override', 1)
                self.check(selection.split('#')[0], 0)  # Integrity policy applies to first use.
            (package / 'my%20yarn!.js').rename(package / 'yarn.js')
            self.check(selection, 1)
            self.assert_cache_status('--check-override', 1)  # Corepack reuses the damaged install.

    def test_custom_tarballs_follow_cached_bin_mapping_and_require_both_pnpm_commands(self):
        yarn = self.package('yarn', 'https%3A%2F%2Fexample.test%2Fy.tgz', {'yarn': 'bin/y.js'}, 'bin/y.js')
        settings = self.cache / 'lastKnownGood.json'
        with patch.dict(os.environ, COREPACK_ENABLE_UNSAFE_CUSTOM_URLS='1'):
            def check(pnpm, offline, online):
                settings.write_text(json.dumps({'yarn': 'https://example.test/y.tgz', 'pnpm': pnpm}))
                self.assert_cache_status('--check-override', offline, network='0')
                self.assert_cache_status('--check-override', online)

            tgz = 'https://example.test/p.tgz'
            check(tgz, 1, 0)
            pnpm = self.pnpm.rename(self.pnpm.parent / 'https%3A%2F%2Fexample.test%2Fp.tgz')
            check(tgz, 0, 0)
            (pnpm / 'pnpm').write_text('# pnpm shell stub\n')
            marker = pnpm / '.corepack'
            marker.write_text(json.dumps({'bin': self.bins | {'pnpm': 'pnpm'}}))
            check(tgz, 1, 1)  # Corepack passes the selected target to Node.
            marker.write_text(json.dumps({'bin': self.bins}))
            (yarn / 'bin/y.js').write_text("var cli = require(__dirname + '/../lib/cli');")
            check(tgz, 1, 1)
            (yarn / 'lib').mkdir()
            (yarn / 'lib/cli.js').write_text('module.exports = {}\n')
            check(tgz, 0, 0)
            js = 'https://example.test/p.js'
            check(js, 1, 1)  # A single-file pnpm download provides pnpm alone.
            self.package('pnpm', 'https%3A%2F%2Fexample.test%2Fp.js', ['pnpm'], 'p.js')
            check(js, 1, 1)
            check('https://example.test/p.zip', 1, 1)
            check('invalid-url', 1, 1)

    def test_classic_cannot_use_a_modern_single_file_marker(self):
        self.package('yarn', '1.22.22', ['yarn', 'yarnpkg'], 'yarn.js')
        self.check('1.22.22', 1)

    def test_url_bin_targets_must_parse_as_javascript_without_executing_them(self):
        sentinel = self.cache / 'executed'
        js = f'require("node:fs").writeFileSync({json.dumps(str(sentinel))}, "ran");\n'.encode()
        url = {'singleFile': None}
        for manager, commands in (('yarn', ('yarn',)), ('pnpm', ('pnpm', 'pnpx'))):
            bins = {name: 'bin/' + name for name in commands}
            package = self.package(manager, 'url-cache-key', bins, bins[manager])
            for dest in bins.values():
                (package / dest).write_bytes(b'#!/usr/bin/env node\n' + js)
            def usable():
                return corepack_defaults.cached_release_is_usable(package, manager, allow_download=False, url=url)

            self.assertTrue(usable())
            for command in commands:
                path = package / bins[command]
                for shebang in (b'#!/bin/sh', b'#! /bin/sh', b'#!/usr/bin/env bash'):
                    with self.subTest(command=command, shebang=shebang):
                        path.write_bytes(shebang + b'\nexec node "$0.js" "$@"\n')
                        self.assertFalse(usable())
                        path.write_bytes(shebang + b'\n' + js)
                        self.assertTrue(usable())  # Node ignores the shebang when the body is JS.
                shutil.copy('/bin/true', path)
                self.assertFalse(usable())
                path.write_bytes(b'')
                self.assertFalse(usable())
                path.write_bytes(js)
        self.assertFalse(sentinel.exists())

    def test_pnpx_needs_its_selected_launcher(self):
        self.package('yarn', '4.9.2', ['yarn', 'yarnpkg'], 'yarn.js')
        self.check('4.9.2', 0)
        launcher = self.pnpm / self.bins['pnpx']
        launcher.unlink()
        self.check('4.9.2', 1)
        launcher.write_text("require('./pnpm.cjs')\n")
        (self.pnpm / '.corepack').write_text(json.dumps({'bin': {'pnpm': self.bins['pnpm']}}))
        self.check('4.9.2', 1)

    def test_pnpx_delegates_to_its_own_sibling(self):
        self.package('yarn', '4.9.2', ['yarn', 'yarnpkg'], 'yarn.js')
        (self.pnpm / self.bins['pnpx']).write_text("import('./pnpm.mjs')\n")
        self.check('4.9.2', 1)
        (self.pnpm / 'bin/pnpm.mjs').write_text("await import('../dist/pnpm.mjs')\n")
        self.check('4.9.2', 1)
        (self.pnpm / 'dist').mkdir()
        (self.pnpm / 'dist/pnpm.mjs').write_text('// bundle\n')
        self.check('4.9.2', 0)

    def test_pnpx_delegate_can_require_native_dependencies(self):
        self.package('yarn', '4.9.2', ['yarn', 'yarnpkg'], 'yarn.js')
        (self.pnpm / self.bins['pnpx']).write_text("import('./pnpm.mjs')\n")
        (self.pnpm / 'bin/pnpm.mjs').write_text("import { wrapperDir } from '../native-binary.mjs'\n")
        self.check('4.9.2', 1)
        (self.pnpm / 'native-binary.mjs').write_text('export const wrapperDir = "."\n')
        (self.pnpm / 'package.json').write_text('{}')
        self.check('4.9.2', 1)
        binary = self.pnpm / 'pnpm-native'
        binary.touch(mode=0o755)
        self.check('4.9.2', 1)

    def test_writable_override_allows_first_use_and_checks_installed_pnpm_without_yarn(self):
        self.assert_cache_status('--check-override', 0)  # No selections yet.
        settings = self.cache / 'lastKnownGood.json'
        settings.write_text('{"pnpm":"12.0.0"}')  # The selected release still needs downloading.
        self.assert_cache_status('--check-override', 0)
        settings.write_text('{"pnpm":"10.0.0"}')
        self.assert_cache_status('--check-override', 0)  # A pnpm-only JS cache.
        (self.pnpm / self.bins['pnpm']).write_text(
            "import '../native-binary.mjs'\n"
            "const getPnpm = new URL('../dist/node_modules/get-pnpm/lib/index.js', import.meta.url)\n"
            "const { downloadPnpmExecutable } = await import(getPnpm)\n"
        )
        (self.pnpm / 'native-binary.mjs').write_text('export const wrapperDir = "."\n')
        (self.pnpm / 'package.json').write_text('{"name":"pnpm","version":"10.0.0"}')
        self.assert_cache_status('--check-override', 1)
        downloader = self.pnpm / 'dist/node_modules/get-pnpm/lib/index.js'
        downloader.parent.mkdir(parents=True)
        downloader.touch()
        self.assert_cache_status('--check-override', 1)
        downloader.write_text('export function downloadPnpmExecutable() {}\n')
        self.assert_cache_status('--check-override', 0)  # Self-contained downloader.
        downloader.write_text(
            "export { downloadPnpmExecutable } from './downloadExecutable.js';\n"
            "export { readProjectPin } from './projectPin.js';\n"
        )
        (downloader.parent / 'downloadExecutable.js').write_text('export function downloadPnpmExecutable() {}\n')
        self.assert_cache_status('--check-override', 1)  # Node links every re-export before calling the downloader.
        (downloader.parent / 'projectPin.js').write_text('export function readProjectPin() {}\n')
        self.assert_cache_status('--check-override', 0)
        self.assert_cache_status('--check-override', 1, network='0')
        (self.pnpm / 'pnpm-native').touch(mode=0o755)
        self.assert_cache_status('--check-override', 1)

    def test_writable_override_checks_installed_modern_yarn_with_pnpm(self):
        (self.cache / 'lastKnownGood.json').write_text(json.dumps({'pnpm': '10.0.0', 'yarn': '4.9.2+sha512.' + '0' * 128}))
        self.assert_cache_status('--check-override', 0)  # Yarn can be installed on first use.
        package = self.package('yarn', '4.9.2', ['yarn', 'yarnpkg'], 'yarn.js')
        self.assert_cache_status('--check-override', 0)
        (package / 'yarn.js').unlink()
        self.assert_cache_status('--check-override', 1)
        (package / '.corepack').unlink()
        (package / 'partial-download').touch()
        self.assert_cache_status('--check-override', 1)  # A damaged release directory still occupies the target.

    def test_first_use_semver_integrity_follows_native_policy_and_signed_registry_exceptions(self):
        self.package('yarn', '4.9.2', ['yarn'], 'yarn.js')
        settings = self.cache / 'lastKnownGood.json'
        for name, version, signed in (('yarn', '4.9.3', False), ('yarn', '1.22.22', True), ('pnpm', '10.0.1', True)):
            selections = {'yarn': '4.9.2', 'pnpm': '10.0.0'}
            for mode, keys, expected in (
                ('strict-ERROR', None, 1), ('error', None, 0 if signed else 1),
                ('error', '', 1), ('ERROR', '0', 1), ('strict-warn', '0', 0), ('ignore', '0', 0),
            ):
                with self.subTest(manager=name, version=version, mode=mode, keys=keys), patch.dict(
                        os.environ, COREPACK_ON_UNVERIFIED_DOWNLOAD=mode, COREPACK_NPM_REGISTRY='https://mirror.invalid'):
                    if keys is None:
                        os.environ.pop('COREPACK_INTEGRITY_KEYS', None)
                    else:
                        os.environ['COREPACK_INTEGRITY_KEYS'] = keys
                    for suffix, status in (('', expected), ('+sha512', expected), ('+sha224.' + 'a' * 56, 0),
                                           ('+sha224.bad', 1), ('+unknown.algorithm', 1)):
                        settings.write_text(json.dumps(selections | {name: version + suffix}))
                        self.assert_cache_status('--check-override', status)
        with patch.dict(os.environ, COREPACK_ON_UNVERIFIED_DOWNLOAD='strict-error', COREPACK_INTEGRITY_KEYS='0'):
            settings.write_text('{"pnpm":"10.0.0","yarn":"4.9.2+invalid.pin"}')
            self.assert_cache_status('--check-override', 0)  # Cached releases bypass the download policy.
            settings.unlink()
            self.assert_cache_status('--check-override', 0)  # Latest lookup supplies a pinned version.

    def test_unusable_custom_keys_only_block_selections_requiring_registry_signatures(self):
        self.package('yarn', '4.9.2', ['yarn'], 'yarn.js')
        settings = self.cache / 'lastKnownGood.json'
        for keys in ('{"npm":[]}', '{}', 'broken', '{"npm":[{"keyid":"fixture","key":"invalid"}]}'):
            with self.subTest(keys=keys), patch.dict(os.environ, COREPACK_INTEGRITY_KEYS=keys):
                for mode in ('error', 'ignore'):
                    with patch.dict(os.environ, COREPACK_ON_UNVERIFIED_DOWNLOAD=mode):
                        for chosen, expected in (('10.0.1', 1), ('10.0.1+sha512.' + '0' * 128, 0),
                                                 ('10.0.0', 0)):
                            settings.write_text(json.dumps({'pnpm': chosen, 'yarn': '4.9.2'}))
                            self.assert_cache_status('--check-override', expected)
                settings.write_text('{"yarn":"4.9.2"}')
                with patch.dict(os.environ, COREPACK_DEFAULT_TO_LATEST='1'):
                    self.assert_cache_status('--check-override', 1)

    def test_registry_selection_may_name_an_existing_release(self):
        yarn = self.package('yarn', '4.9.2', ['yarn'], 'yarn.js')
        self.assert_cache_status('--check-override', 0)
        (self.pnpm / self.bins['pnpx']).unlink()
        self.assert_cache_status('--check-override', 1)
        # An explicit, different selection still permits its own first-use download.
        (self.cache / 'lastKnownGood.json').write_text('{"pnpm":"9.1.0"}')
        self.assert_cache_status('--check-override', 0)
        (yarn / 'yarn.js').unlink()
        self.assert_cache_status('--check-override', 1)

    def test_downloader_resolves_transitive_modules_without_evaluating_them(self):
        launcher = self.pnpm / self.bins['pnpm']
        modules = self.pnpm / 'dist/node_modules'
        lib = modules / 'get-pnpm/lib'
        lib.mkdir(parents=True)
        (lib / 'index.js').write_text("export { downloadPnpmExecutable } from './download.js'\n")
        (lib / 'download.js').write_text(
            "import './npmConfig.js'\nexport function downloadPnpmExecutable() {}\n"
        )
        (lib / 'npmConfig.js').write_text("import './registry.js'\n")
        check = corepack_defaults.pnpm_downloader_is_readable
        self.assertFalse(check(launcher))
        (lib / 'registry.js').write_text("import './npmConfig.js'; import 'config/registry';\n")
        self.assertFalse(check(launcher))
        dep = modules / 'config'
        dep.mkdir()
        (dep / 'package.json').write_text('{"exports":{"./registry":{"import":"./selected.cjs"}}}')
        (dep / 'selected.cjs').write_text(
            "const parse = require('./parse');\ntry { require('optional-native-module') } catch {}\n"
        )
        self.assertFalse(check(launcher))  # The ESM exports map selects a CommonJS dependency.
        (dep / 'parse.js').write_text("throw new Error('cached code must never execute')\n")
        self.assertTrue(check(launcher))
        (lib / 'registry.js').unlink()
        self.assertFalse(check(launcher))  # An installed entry still needs its indirect registry module.

    def test_downloader_links_only_the_api_required_by_the_selected_wrapper(self):
        launcher = self.pnpm / self.bins['pnpm']
        launcher.write_text(
            "const { corepackDownloadOptions: options, downloadPnpmExecutable } = "
            "await import(GET_PNPM).catch(() => {})\n"
        )
        lib = self.pnpm / 'dist/node_modules/get-pnpm/lib'
        lib.mkdir(parents=True)
        entry = lib / 'index.js'
        options = "export function corepackDownloadOptions() {}\n"
        download = "export function downloadPnpmExecutable() {}\n"
        check = corepack_defaults.pnpm_downloader_is_readable
        for partial in (options, download):
            entry.write_text(partial)
            self.assertFalse(check(launcher))
        entry.write_text(options + download)
        self.assertTrue(check(launcher))  # Complete self-contained downloader.
        (lib / 'options.js').write_text(options)
        impl = lib / 'executable.js'
        impl.write_text('export function fetchBinary() {}\n')
        entry.write_text("export { corepackDownloadOptions } from './options.js'\n")
        self.assertFalse(check(launcher))  # Only the first complete re-export survived.
        entry.write_text("export * from './options.js'; export { fetchBinary as downloadPnpmExecutable } "
                         "from './executable.js'\n")
        self.assertTrue(check(launcher))
        impl.write_text('const interruptedRestore = true\n')
        self.assertFalse(check(launcher))  # File survived but the re-exported binding did not.
        launcher.write_text("const { downloadPnpmExecutable } = await import(GET_PNPM)\n")
        entry.write_text(download)
        self.assertTrue(check(launcher))  # Earlier wrappers supply their own options.

    def test_writable_override_checks_yarn_classic_without_a_pnpm_selection(self):
        (self.cache / 'lastKnownGood.json').write_text('{"yarn":"1.22.22"}')
        package = self.package('yarn', '1.22.22', {'yarn': './bin/yarn.js'}, 'bin/yarn.js')
        self.assert_cache_status('--check-override', 1)
        (package / 'lib').mkdir()
        (package / 'lib/cli.js').write_text('// bundle\n')
        self.assert_cache_status('--check-override', 0)

    def test_offline_override_requires_a_cache_and_resolvable_selections(self):
        missing = self.cache / 'new-cache'
        self.assert_cache_status('--check-override', 1, network='0', cache=missing)
        self.assert_cache_status('--check-override', 0, network='1', cache=missing)
        self.assertFalse(missing.exists())

        self.package('yarn', '4.9.2', ['yarn', 'yarnpkg'], 'yarn.js')
        self.assert_cache_status('--check-override', 1, network='0')
        settings = self.cache / 'lastKnownGood.json'
        for content in ('{', '{}', '{"pnpm":"10.0.0"}', '{"yarn":"4.9.2"}'):
            with self.subTest(content=content):
                settings.write_text(content)
                self.assert_cache_status('--check-override', 1, network='0')
                self.assertEqual(settings.read_text(), content)

    def test_offline_implicit_selections_follow_the_installed_corepack(self):
        # The installed package contains only its manifest and a non-executable
        # CLI placeholder. Readiness must never run it or a cached launcher.
        corepack = self.cache / 'image/corepack/dist/corepack.js'
        corepack.parent.mkdir(parents=True)
        corepack.touch()
        manifest = corepack.parent.parent / 'package.json'
        manifest.write_text('{"name":"corepack","version":"0.36.0"}')
        metadata = self.cache / 'image/corepack-builtin-defaults.json'
        metadata.write_text('{"corepack":"0.36.0","pnpm":"10.0.0","yarn":"1.22.22+sha1.0123"}')
        settings = self.cache / 'lastKnownGood.json'
        yarn = self.package('yarn', '1.22.22', {'yarn': './bin/yarn.js'}, 'bin/yarn.js')
        (yarn / 'lib').mkdir()
        (yarn / 'lib/cli.js').write_text('// cli\n')
        with (patch.object(corepack_defaults, 'COREPACK', corepack),
              patch.object(corepack_defaults, 'BUILTIN_DEFAULTS', metadata),
              patch.dict(os.environ, COREPACK_DEFAULT_TO_LATEST='0')):
            def usable(online=False):
                return corepack_defaults.cache_is_usable(self.cache, allow_download=online)

            self.assertTrue(usable())  # Both unrecorded.
            self.assertTrue(usable(online=True))
            self.assertFalse(settings.exists())
            for content in ('{', '{"pnpm":"10.0.0"}', '{"yarn":"1.22.22"}', '{"yarn":null,"pnpm":""}'):
                with self.subTest(settings=content):
                    settings.write_text(content)
                    self.assertTrue(usable())
                    self.assertEqual(settings.read_text(), content)

            settings.write_text('{"pnpm":"10.0.1"}')
            self.assertFalse(usable())  # Explicit selections take precedence.
            self.assertTrue(usable(online=True))  # A missing selected package can be installed.
            settings.write_text('{"pnpm":"10.0.0"}')
            with patch.dict(os.environ, COREPACK_DEFAULT_TO_LATEST='1'):
                self.assertFalse(usable())  # This Corepack setting needs a registry lookup.
            manifest.write_text('{"name":"corepack","version":"0.37.0"}')
            self.assertFalse(usable())  # An independently upgraded Corepack has different defaults.
            self.assertFalse(usable(online=True))
            manifest.write_text('{"name":"corepack","version":"0.36.0"}')
            (yarn / 'lib/cli.js').unlink()
            self.assertFalse(usable())  # Implicit Classic still needs its bundle.
            self.assertFalse(usable(online=True))
            (yarn / 'lib/cli.js').write_text('module.exports = {}\n')
            settings.unlink()
            self.assertTrue(usable(online=True))
            (self.pnpm / self.bins['pnpx']).unlink()
            self.assertFalse(usable(online=True))  # No lastKnownGood file and an unusable built-in.
            settings.write_text('{"yarn":"1.22.22"}')
            self.assertFalse(usable())  # Implicit pnpm still needs pnpx.
            self.assertFalse(usable(online=True))
            shutil.rmtree(self.pnpm)
            self.assertTrue(usable(online=True))  # An absent built-in, unlike a damaged one, is installable.

    def test_offline_override_checks_the_selected_pnpm_pnpx_and_yarn(self):
        yarn = self.package('yarn', '4.9.2', ['yarn', 'yarnpkg'], 'yarn.js')
        settings = self.cache / 'lastKnownGood.json'
        for pnpm_version, yarn_version, expected in (
            ('10.0.1', '4.9.2', 1), ('10.0.0', '4.9.3', 1), ('10.0.0+sha512.0123', '4.9.2', 0),
        ):
            with self.subTest(pnpm=pnpm_version, yarn=yarn_version):
                content = json.dumps({'pnpm': pnpm_version, 'yarn': yarn_version})
                settings.write_text(content)
                self.assert_cache_status('--check-override', expected, network='0')
                self.assertEqual(settings.read_text(), content)

        for launcher in (self.pnpm / self.bins['pnpm'], self.pnpm / self.bins['pnpx'], yarn / 'yarn.js'):
            with self.subTest(launcher=launcher.name):
                content = launcher.read_bytes()
                launcher.unlink()
                self.assert_cache_status('--check-override', 1, network='0')
                launcher.write_bytes(content)

    @unittest.skipUnless(sys.platform == 'linux', 'Uses Linux directory permissions')
    def test_first_use_requires_access_to_staging_and_release_directories(self):
        identity = {'user': 65532, 'group': 65532, 'extra_groups': ()} if os.getuid() == 0 else {}
        self.cache.chmod(0o777)
        staging = self.cache / 'v1'
        staging.chmod(0o777)
        self.addCleanup(staging.chmod, 0o755)
        settings = self.cache / 'lastKnownGood.json'
        helper = HELPER.read_bytes()

        def check(expected):
            result = subprocess.run([sys.executable, '-', '--check-override', str(self.cache)],
                                    env=dict(os.environ, COREPACK_ENABLE_NETWORK='1', COREPACK_DEFAULT_TO_LATEST='1'),
                                    input=helper, capture_output=True, **identity)
            self.assertEqual(result.returncode, expected, result.stderr)

        for manager in ('pnpm', 'yarn'):
            versions = staging / manager
            versions.mkdir(exist_ok=True)
            versions.chmod(0o777)
            self.addCleanup(versions.chmod, 0o755)
        for name in ('yarn', 'pnpm'):
            with self.subTest(manager=name):
                settings.write_text(json.dumps({name: '9.1.0'}))
                settings.chmod(0o644)
                versions = staging / name
                versions.chmod(0o700 if identity else 0o000)
                check(1)  # Release cannot be looked up at all.
                versions.chmod(0o555)
                check(1)  # A missing release cannot be created here.
                versions.chmod(0o333)
                check(1)  # Corepack cannot list the installed releases.
                versions.chmod(0o777)
                staging.chmod(0o555)
                check(1)  # Corepack also needs to stage its download in v1.
                staging.chmod(0o777)
                release = versions / '9.1.0'
                release.symlink_to('missing')
                check(1)  # A dangling link still occupies the release destination.
                release.unlink()
                check(0)
                settings.unlink()
                check(0)  # Both versions can be provisioned after a registry lookup.
                versions.chmod(0o333)
                check(1)
                versions.chmod(0o555)
                check(1)
                versions.chmod(0o777)
                staging.chmod(0o700 if identity else 0o000)
                check(1)  # Writable root but inaccessible v1, with no lastKnownGood file.
                staging.chmod(0o777)

    @unittest.skipUnless(sys.platform == 'linux' and os.uname().machine in ('aarch64', 'x86_64'),
                         'Checks the supported Linux devbox architectures')
    def test_native_launcher_checks_the_architecture_of_its_selected_executable(self):
        self.package('yarn', '4.9.2', ['yarn'], 'yarn.js')
        (self.pnpm / self.bins['pnpm']).write_text("import '../native-binary.mjs'\n")
        (self.pnpm / 'native-binary.mjs').write_text('export const wrapperDir = "."\n')
        (self.pnpm / 'package.json').write_text('{"name":"pnpm","version":"10.0.0"}')
        (self.cache / 'lastKnownGood.json').write_text('{"pnpm":"10.0.0","yarn":"4.9.2"}')
        self.assert_cache_status('--check-override', 1, network='1')  # No native binary or downloader.
        self.assert_cache_status('--check-override', 1, network='0')
        bundled = self.pnpm / 'pnpm-native'
        shutil.copy('/bin/true', bundled)
        self.assert_cache_status('--check-override', 0, network='0')
        self.assert_cache_status('--check-override', 0, network='1')  # Installed binaries need no downloader.
        helper = self.pnpm / 'native-binary.mjs'
        helper_code = helper.read_bytes()
        helper.write_bytes(b'')
        self.assert_cache_status('--check-override', 1, network='0')
        helper.write_bytes(helper_code)
        host_elf = bundled.read_bytes()
        machine = int.from_bytes(host_elf[18:20], 'little')
        arch, other = {62: ('x64', 183), 183: ('arm64', 62)}[machine]
        foreign_elf = host_elf[:18] + other.to_bytes(2, 'little') + host_elf[20:]
        self.check('4.9.2', 0)
        bundled.write_bytes(foreign_elf)
        self.check('4.9.2', 1)
        (self.cache / 'lastKnownGood.json').write_text('{"pnpm":"10.0.0"}')
        self.assert_cache_status('--check-override', 1)

        # A platform package outranks pnpm-native, even when its contents
        # were restored from a different architecture than its name.
        platform = self.pnpm / 'node_modules/@pnpm' / f'exe.linux-{arch}' / 'pnpm'
        platform.parent.mkdir(parents=True)
        shutil.copy('/bin/true', platform)
        self.assert_cache_status('--check-override', 0)
        self.check('4.9.2', 0)
        bundled.write_bytes(host_elf)
        platform.write_bytes(foreign_elf)
        self.check('4.9.2', 1)
        platform.chmod(0o644)
        platform.write_bytes(host_elf)
        self.check('4.9.2', 1)

        # A scoped wrapper's enclosing node_modules is two levels up.
        (self.pnpm / 'package.json').write_text('{"name":"@pnpm/exe"}')
        outer = self.pnpm.parent.parent / '@pnpm' / f'exe.linux-{arch}' / 'pnpm'
        outer.parent.mkdir(parents=True)
        platform.rename(outer)
        outer.chmod(0o755)
        outer.write_bytes(foreign_elf)
        self.check('4.9.2', 1)
        outer.write_bytes(host_elf)
        self.check('4.9.2', 0)
