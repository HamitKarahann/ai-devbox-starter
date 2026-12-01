"""Merge Corepack defaults or check the launchers selected in an existing cache."""

import json
import os
import re
import struct
import subprocess
import sys
import tempfile
from pathlib import Path


COREPACK = Path("/usr/local/bin/corepack")
BUILTIN_DEFAULTS = Path(__file__).with_name("corepack-builtin-defaults.json")
MANAGERS = ("pnpm", "yarn")
VERSION = re.compile(r"v?(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)(?:\+[0-9A-Za-z.-]+)?")


def invalid_json_constant(token):
    raise ValueError(f"Invalid JSON number: {token}")


def read_defaults(path, *, backup_invalid=False):
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return {}
    try:
        values = json.loads(content.decode("utf-8"), parse_constant=invalid_json_constant)
        if not isinstance(values, dict):
            raise ValueError(f"Expected a JSON object in {path}")
        return values
    except ValueError:
        if not backup_invalid:
            raise
    # Keep the exact input, including invalid UTF-8, before the merger can
    # replace the settings. A failed backup leaves the original in place.
    backup = tempfile.NamedTemporaryFile(dir=path.parent, prefix=f"{path.name}.corrupt-", delete=False)
    try:
        with backup:
            backup.write(content)
            backup.flush()
            os.fsync(backup.fileno())
    except OSError:
        Path(backup.name).unlink(missing_ok=True)
        raise
    print(f"Saved invalid Corepack defaults to {backup.name}", file=sys.stderr)
    return {}


def corepack_version():
    # npm links the CLI to <package>/dist/corepack.js.
    manifest = read_defaults(COREPACK.resolve().parents[1] / "package.json")
    return manifest.get("version") if manifest.get("name") == "corepack" else None


def record_builtins():
    # Corepack embeds these defaults in its CLI bundle. Observe its own
    # resolver at image build time, before it can install or run a manager.
    version = corepack_version()
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise ValueError("Could not identify the installed Corepack version")
    builtins = {"corepack": version}
    with tempfile.TemporaryDirectory() as home:
        env = {
            "HOME": home, "PATH": "/usr/local/bin:/usr/bin:/bin", "COREPACK_HOME": home,
            "COREPACK_ENABLE_NETWORK": "0", "COREPACK_DEFAULT_TO_LATEST": "0",
            "COREPACK_ENABLE_PROJECT_SPEC": "0", "COREPACK_ENABLE_ENV_FILE": "0", "DEBUG": "corepack",
        }
        for name in MANAGERS:
            probe = subprocess.run([COREPACK, name, "--version"], cwd=home, env=env, capture_output=True, text=True)
            selected = re.findall(rf" defaulting to internal config {name}@(\S+)$", probe.stderr, re.MULTILINE)
            if probe.returncode == 0 or len(selected) != 1 or not VERSION.fullmatch(selected[0]):
                raise ValueError(f"Could not determine Corepack {version}'s built-in {name} version")
            builtins[name] = selected[0]
    return builtins


def readable_file(path):
    return path.is_file() and os.access(path, os.R_OK)


def readable_code(path):
    # Node accepts a zero-byte JavaScript file as a successful no-op.
    return readable_file(path) and path.stat().st_size > 0


def directory_can_accept_writes(path):
    # A missing directory can be created under its nearest existing parent.
    # lstat distinguishes absence from an inaccessible or dangling ancestor.
    for directory in (path, *path.parents):
        try:
            directory.lstat()
        except FileNotFoundError:
            continue
        return directory.is_dir() and os.access(directory, os.W_OK | os.X_OK)
    return False


def executable_matches_machine(binary, machine):
    # Inspect the ELF header without running a program from the user's cache.
    # Both devbox targets use ELF64, little-endian, version 1.
    if not os.access(binary, os.X_OK):
        return False
    with binary.open("rb") as stream:
        header = stream.read(64)
    if len(header) != 64 or not header.startswith(b"\x7fELF\x02\x01\x01"):
        return False
    elf_type, elf_machine = struct.unpack_from("<HH", header, 16)
    return elf_type in (2, 3) and elf_machine == machine  # ET_EXEC or ET_DYN (PIE).


def pnpm_downloader_is_readable(launcher):
    # Native wrappers import get-pnpm relative to bin/pnpm.mjs. Check its
    # dependency graph only when the wrapper actually needs a download.
    entry = launcher.parent.parent / "dist/node_modules/get-pnpm/lib/index.js"
    if not readable_code(entry):
        return False
    checker = Path(__file__).resolve().with_name("check-pnpm-downloader.mjs")
    try:
        # Keep NODE_OPTIONS preloads and loader hooks out of this static probe.
        result = subprocess.run(
            ["/usr/local/bin/node", "--expose-internals", "--experimental-import-meta-resolve",
             "--experimental-vm-modules", checker, entry.resolve(), launcher.resolve()],
            cwd="/", env={}, capture_output=True, timeout=15)
    except subprocess.TimeoutExpired:
        return False
    return result.returncode == 0


def has_pnpm_binary(package, manifest, launcher, *, allow_download):
    # Native pnpm wrappers use a platform package when installed, or their
    # adjacent pnpm-native binary when provisioned by Corepack.
    targets = {"aarch64": ("arm64", 183), "x86_64": ("x64", 62)}  # ELF e_machine values.
    target = targets.get(os.uname().machine)
    if target is None:
        return False
    arch, machine = target
    # The wrapper climbs one directory per package-name segment to locate
    # the enclosing node_modules, including the scope for @pnpm/exe.
    enclosing_modules = package.parent
    name = manifest.get("name")
    if isinstance(name, str):
        for _ in range(name.count("/")):
            enclosing_modules = enclosing_modules.parent
    for suffix in ("", "-musl"):
        platform_bin = Path("@pnpm") / f"exe.linux-{arch}{suffix}" / "pnpm"
        for modules in (package / "node_modules", enclosing_modules):
            binary = modules / platform_bin
            if binary.is_file():
                return executable_matches_machine(binary, machine)
    binary = package / "pnpm-native"
    if allow_download and not os.path.lexists(binary):
        # The wrapper writes the executable beside the resolved native-binary.mjs.
        version = manifest.get("version")
        return (isinstance(version, str) and VERSION.fullmatch(version) is not None
                and directory_can_accept_writes(package) and pnpm_downloader_is_readable(launcher))
    return not binary.is_symlink() and binary.is_file() and executable_matches_machine(binary, machine)


def url_launcher_has_js_syntax(launcher, header):
    # Corepack passes URL bin targets directly to Node, regardless of their
    # shebang. Check syntax without evaluating any code from the cache.
    if header.startswith(b"\x7fELF"):
        return False
    launcher = launcher.resolve()
    args = ["/usr/local/bin/node", "--check"]
    with launcher.open("rb") as stream:
        if launcher.suffix in ("", ".js", ".cjs", ".mjs", ".ts", ".cts", ".mts"):
            args.append(str(launcher))
        else:
            # Node can run CommonJS from an unrecognized file extension,
            # although --check rejects such a filename as its argument.
            args.extend(["--input-type=commonjs", "-"])
        return subprocess.run(args, stdin=stream, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              cwd="/", env={}).returncode == 0


def pnpm_launcher_is_usable(launcher, *, allow_download, custom_url=False):
    # pnpx and older CommonJS shims can delegate to a sibling entry point.
    # Node resolves these imports relative to the real file, including links.
    seen = set()
    while readable_code(launcher):
        launcher = launcher.resolve()
        if launcher in seen:
            return False
        seen.add(launcher)
        with launcher.open("rb") as stream:
            header = stream.read(16 * 1024)
        # Corepack always passes this file to Node. Custom pnpm archives
        # can instead advertise their shell stub or a standalone ELF.
        if header.startswith((b"# ", b"\x7fELF")):
            return False
        if custom_url and not url_launcher_has_js_syntax(launcher, header):
            return False
        sibling = re.search(rb"""(?:import|require)\(\s*['"]\./(pn(?:pm|px)\.[cm]?js)['"]\s*\)""", header)
        if not sibling:
            break
        launcher = launcher.parent / sibling[1].decode("ascii")
    else:
        return False

    package = launcher.parent.parent
    if b"../native-binary.mjs" in header:
        helper = package / "native-binary.mjs"
        if not readable_code(helper):
            return False
        package = helper.resolve().parent
        manifest = package / "package.json"
        if not readable_file(manifest):
            return False
        return has_pnpm_binary(package, read_defaults(manifest), launcher, allow_download=allow_download)
    bundle = re.search(rb"""(?:import|require)\(\s*['"]\.\./dist/(pn(?:pm|px)\.[cm]?js)['"]\s*\)""", header)
    return not bundle or readable_code(package / "dist" / bundle[1].decode("ascii"))


def configured_bins(manager, version):
    # Corepack's semver specs choose the bin map by release line, including
    # prereleases of that line. URL specs have no configured bin map.
    major = int(version.lstrip("v").split(".", 1)[0])
    if manager == "yarn":
        return {"yarn": "./bin/yarn.js", "yarnpkg": "./bin/yarn.js"} if major < 2 else ["yarn", "yarnpkg"]
    extension = "js" if major < 6 else "cjs" if major < 11 else "mjs"
    return {name: f"./bin/{name}.{extension}" for name in ("pnpm", "pnpx")}


def cached_release_is_usable(package, manager, *, allow_download, url=None):
    marker = package / ".corepack"
    if not readable_file(marker):
        return False
    bins = read_defaults(marker).get("bin")
    if bins is None and url is None:
        # runVersion uses installSpec.bin ?? installSpec.spec.bin. An empty
        # map or list is an explicit override and still has to supply the bins.
        bins = configured_bins(manager, package.name)
    if url is not None and isinstance(bins, list):
        # Corepack runs a list entry from the URL basename for single-file JS.
        required = ("pnpm", "pnpx") if manager == "pnpm" else ("yarn",)
        if not url["singleFile"] or not all(name in bins for name in required):
            return False
        bins = dict.fromkeys(required, url["singleFile"])
    if manager == "pnpm":
        return isinstance(bins, dict) and all(
            isinstance(bins.get(name), str) and
            pnpm_launcher_is_usable(package / bins[name].lstrip("/"), allow_download=allow_download,
                                    custom_url=url is not None)
            for name in ("pnpm", "pnpx")
        )
    classic = manager == "yarn" and package.name.startswith(("0.", "1."))
    if isinstance(bins, dict) and isinstance(bins.get(manager), str):
        launcher = package / bins[manager].lstrip("/")
    elif manager == "yarn" and not classic and isinstance(bins, list) and manager in bins:
        # Corepack downloads modern Yarn as a single yarn.js file.
        launcher = package / "yarn.js"
    else:
        return False
    if not readable_code(launcher):
        return False
    if url is not None:
        with launcher.open("rb") as stream:
            header = stream.read(4096)
        if not url_launcher_has_js_syntax(launcher, header):
            return False
        # A custom tarball can also contain Yarn Classic's published wrapper.
        classic = b"require(__dirname + '/../lib/cli')" in header
    if classic:
        # Classic's bin/yarn.js requires ../lib/cli from its release tarball.
        lib = launcher.resolve().parent.parent / "lib"
        for candidate in (lib / "cli", lib / "cli.js", lib / "cli/index.js"):
            if candidate.is_file():
                return readable_code(candidate)
        return False
    return True


def custom_url_details(selection):
    # Match Corepack's WHATWG URL normalization, fragment handling and
    # encodeURIComponent exactly. Only interpret the URL as data.
    probe = subprocess.run(
        ["/usr/local/bin/node", "-e", """
          const url = URL.parse(JSON.parse(require('node:fs').readFileSync(0, 'utf8')));
          if (!url) process.exit(1);
          const path = require('node:path').posix;
          const href = url.hash ? url.href.slice(0, -url.hash.length) : url.href;
          const ext = path.extname(url.pathname);
          process.stdout.write(JSON.stringify({
            directory: encodeURIComponent(href),
            singleFile: ext === '.js' ? path.basename(url.pathname) : null,
            build: url.hash.slice(1),
            downloadable: ['http:', 'https:', 'data:'].includes(url.protocol) && ['.js', '.tgz'].includes(ext)
          }));
        """], input=json.dumps(selection), capture_output=True, text=True, cwd="/", env={})
    return json.loads(probe.stdout) if probe.returncode == 0 else None


def npm_trust_has_keys():
    # Unset uses the bundled keys. An empty string or "0" explicitly skips
    # verification; the caller handles the download policy in that case.
    keys = os.environ.get("COREPACK_INTEGRITY_KEYS")
    if keys in (None, "", "0"):
        return True
    # Corepack expects npm key IDs and PEM public-key bodies. A particular
    # registry signature can only be matched once its metadata is available.
    probe = subprocess.run(
        ["/usr/local/bin/node", "-e", r"""
          const {npm} = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
          const usable = Array.isArray(npm) && npm.some(entry => {
            if (!entry || typeof entry.keyid !== 'string' || !entry.keyid || typeof entry.key !== 'string')
              return false;
            try {
              const pem = ['-----BEGIN PUBLIC KEY-----', entry.key, '-----END PUBLIC KEY-----'].join('\n');
              require('node:crypto').createPublicKey(pem);
              return true;
            } catch { return false; }
          });
          process.exitCode = usable ? 0 : 1;
        """], input=keys, text=True, cwd="/", env={},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return probe.returncode == 0


def integrity_permits_download(build, *, can_verify_signature):
    # installVersion consults the policy only on a cache miss. pnpm and
    # Classic can verify the signed npm tarball unless the caller disables
    # keys. Modern Yarn uses a single JS file, even with an npm mirror.
    can_verify_signature = can_verify_signature and os.environ.get("COREPACK_INTEGRITY_KEYS") not in ("", "0")
    fields = build.split(".")
    digest = fields[1] if len(fields) > 1 else ""
    if not digest:
        mode = os.environ.get("COREPACK_ON_UNVERIFIED_DOWNLOAD", "").upper()
        if mode == "STRICT-ERROR" or (mode == "ERROR" and not can_verify_signature):
            return False
        if can_verify_signature and not npm_trust_has_keys():
            return False
        if not build:
            return True  # Corepack defaults the hash algorithm to SHA-512.
    # Ask the same Node crypto implementation Corepack uses which hashes it
    # accepts. No artifact bytes are available until the actual download.
    probe = subprocess.run(
        ["/usr/local/bin/node", "-e", """
          const [algorithm, digest, signed] = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
          const hash = name => require('node:crypto').createHash(name).digest('hex');
          try {
            const sample = hash(algorithm);
            const possible = digest ? /^[0-9a-f]+$/.test(digest) && digest.length === sample.length
              : !signed || sample === hash('sha512');
            process.exitCode = possible ? 0 : 1;
          } catch { process.exitCode = 1; }
        """], input=json.dumps([fields[0], digest, can_verify_signature]), text=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd="/", env={})
    return probe.returncode == 0


def selected_manager_is_readable(cache, manager, selection, *, allow_download=False):
    versions = cache / "v1" / manager
    version = VERSION.fullmatch(selection) if isinstance(selection, str) else None
    url = None
    if selection is not None and not version:
        if not isinstance(selection, str) or os.environ.get("COREPACK_ENABLE_UNSAFE_CUSTOM_URLS") != "1":
            return False
        url = custom_url_details(selection)
        if url is None:
            return False
    # Semver resolution enumerates the installed versions. URLs resolve directly.
    if url is None and os.path.lexists(versions) and not (versions.is_dir() and os.access(versions, os.R_OK | os.X_OK)):
        return False
    if selection is not None:
        package = versions / (url["directory"] if url is not None else version[1])
        try:
            package.lstat()
        except FileNotFoundError:
            pass
        except OSError:
            return False
        else:
            try:
                return cached_release_is_usable(package, manager, allow_download=allow_download, url=url)
            except (OSError, ValueError):
                return False  # Cache paths can contain private URL query parameters.
    # New releases are staged in v1 and renamed into the manager directory.
    if not (allow_download and directory_can_accept_writes(versions.parent) and directory_can_accept_writes(versions)):
        return False
    if url is not None:
        return (url["downloadable"] and not (manager == "pnpm" and url["singleFile"])
                and integrity_permits_download(url["build"], can_verify_signature=False))
    if version is not None:
        signed_tarball = manager == "pnpm" or version[1].startswith(("0.", "1."))
        return integrity_permits_download(selection.partition("+")[2], can_verify_signature=signed_tarball)
    # With no selection, Corepack fetches and verifies the signed registry
    # metadata before it can choose an installed version or download one.
    if not npm_trust_has_keys():
        return False
    if not versions.exists():
        return True
    # A registry lookup could select an existing release. Check those candidates
    # without contacting the registry or executing binaries from the user's cache.
    return all(cached_release_is_usable(path, manager, allow_download=True)
               for path in versions.iterdir() if VERSION.fullmatch(path.name))


def cache_is_usable(cache, *, allow_download=False):
    settings = cache / "lastKnownGood.json"
    if settings.exists() and not readable_file(settings):
        return False
    try:
        defaults = read_defaults(settings)
    except ValueError:
        defaults = {}  # Corepack ignores malformed lastKnownGood.json.
    selections = {name: value for name, value in defaults.items() if isinstance(value, str) and value}
    missing = [name for name in MANAGERS if name not in selections]
    if missing and os.environ.get("COREPACK_DEFAULT_TO_LATEST") == "0":
        builtins = read_defaults(BUILTIN_DEFAULTS)
        if not builtins.get("corepack") or builtins["corepack"] != corepack_version():
            return False
        if not all(isinstance(builtins.get(name), str) for name in missing):
            return False
        selections = builtins | selections
    allow_download = allow_download and directory_can_accept_writes(cache)
    return all(selected_manager_is_readable(cache, name, selections.get(name), allow_download=allow_download)
               for name in MANAGERS)


def write_defaults(path, values):
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as stream:
        try:
            if path.exists():
                os.fchmod(stream.fileno(), path.stat().st_mode & 0o777)
            json.dump(values, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.replace(stream.name, path)
        finally:
            Path(stream.name).unlink(missing_ok=True)


def merge_defaults(bundled_path, cache):
    settings = cache / "lastKnownGood.json"
    snapshot = cache / ".devbox-defaults.json"
    bundled = read_defaults(bundled_path)
    previous = read_defaults(snapshot)
    current = read_defaults(settings, backup_invalid=True)
    merged = current.copy()
    managed = {}
    pending = {}
    for manager, version in bundled.items():
        # A normal snapshot holds a version string. During an upgrade it can
        # hold both versions until lastKnownGood.json has been replaced.
        last = previous.get(manager, [])
        accepted = last if isinstance(last, list) else [last]
        selection = current.get(manager)
        has_selection = isinstance(selection, str) and bool(selection)
        if not has_selection or selection in accepted:
            merged[manager] = version
            managed[manager] = version
            pending[manager] = [selection, version] if has_selection and selection != version else version

    if merged != current:
        if pending != previous:
            write_defaults(snapshot, pending)
            previous = pending
        write_defaults(settings, merged)
    if managed != previous:
        write_defaults(snapshot, managed)


if __name__ == "__main__":
    try:
        if sys.argv[1] == "--record-builtins":
            print(json.dumps(record_builtins()))
            sys.exit(0)
        if sys.argv[1] in ("--check-cache", "--check-override"):
            allow_download = sys.argv[1] == "--check-override" and os.environ.get("COREPACK_ENABLE_NETWORK") != "0"
            usable = cache_is_usable(Path(sys.argv[2]), allow_download=allow_download)
            sys.exit(0 if usable else 1)
        merge_defaults(Path(sys.argv[1]), Path(sys.argv[2]))
    except (OSError, ValueError) as error:
        if sys.argv[1] in ("--check-cache", "--check-override"):
            # Cache and bin paths can include credentials from a custom URL.
            sys.exit("Could not read the Corepack cache. Check cache permissions and metadata.")
        sys.exit(f"Could not read or update Corepack defaults: {error}")
