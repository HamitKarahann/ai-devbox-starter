"""Run one selected council participant in a fresh working directory."""
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import select
import selectors
import shutil
import signal
import subprocess
import tempfile
import time
from typing import Callable


PARTICIPANTS = ("codex", "claude", "cursor", "copilot", "gemini", "qwen", "kimi", "opencode", "kilo")
MAX_STREAM_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class Invocation:
    argv: list[str]
    stdin: str | None
    env: dict[str, str] = field(default_factory=dict)
    during_call: Callable[[], AbstractContextManager] = nullcontext


@dataclass(frozen=True)
class Adapter:
    binary: str
    version_args: tuple[str, ...]
    help_args: tuple[str, ...]
    required_flags: tuple[str, ...]
    prepare: Callable[[str, Path], Invocation] | None
    decode: Callable[[str, Path], str] | None = None
    manual_reason: str = ""
    probe_env: Callable[[Path], dict[str, str]] | None = None
    # For interactive protocols, a packaged driver speaks to the selected native
    # executable inside the same bounded process group.
    driver: tuple[str, ...] = ()

    def check_automatic(self, work):
        # Use the real preparation path with no packet or model process. Some
        # version/help commands create files, so use a separate pristine workspace.
        with tempfile.TemporaryDirectory(dir=work) as directory:
            invocation = self.prepare("", Path(directory))
            if invocation.argv[0] != self.binary:
                raise ParticipantError(f"Unexpected executable in {self.binary} invocation")
            with invocation.during_call():
                pass


def adapter_for(name):
    from council_primary import ADAPTERS as primary
    from council_other import ADAPTERS as other

    return (primary | other)[name]


class ParticipantError(ValueError):
    pass


def git_worktree_roots(*, linked=False):
    """Return the caller's Git worktree and, on request, its separate primary checkout."""
    if any(os.environ.get(key) for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")):
        raise ParticipantError("Cannot verify project configuration with a Git directory override")
    cwd = Path.cwd()
    marker = next((p / ".git" for p in (cwd, *cwd.parents) if (p / ".git").exists()), None)
    if marker is None:
        return None, None

    # These built-in Git queries read repository metadata without running user
    # hooks, agents or plugins. Resolve git outside the project's search path.
    def git(*args):
        try:
            return subprocess.run(["git", "-C", str(marker.parent), *args], env=os.environ | {"PATH": os.defpath},
                                  stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            raise ParticipantError("Cannot read Git worktree metadata") from None

    top = git("rev-parse", "--show-toplevel")
    indirect = marker.is_file() or (marker / "commondir").exists()
    if top.returncode:
        if indirect:
            raise ParticipantError("Cannot verify the linked Git worktree")
        # A plain .git directory that Git does not recognize gives the native
        # file search no reliable stopping point; search all ancestors.
        return None, None
    root = Path(os.fsdecode(top.stdout.removesuffix(b"\n")))
    if not root.is_absolute() or not cwd.is_relative_to(root):
        raise ParticipantError("Cannot verify the Git worktree boundary")
    if not linked or not indirect:
        return root, None

    listing = git("worktree", "list", "--porcelain", "-z")
    first = listing.stdout.split(b"\0\0", 1)[0].split(b"\0")
    primary = Path(os.fsdecode(first[0].removeprefix(b"worktree ")))
    if listing.returncode or not first[0].startswith(b"worktree ") or not primary.is_absolute():
        raise ParticipantError("Cannot verify the primary Git worktree")
    return root, primary if b"bare" not in first and primary != root else None


def google_credentials_env():
    """Keep the Google SDK's credential paths relative to the original cwd."""
    overrides = {}
    for key in ("GOOGLE_APPLICATION_CREDENTIALS", "google_application_credentials"):
        value = os.environ.get(key)
        if value and not os.path.isabs(value):
            overrides[key] = os.path.join(os.getcwd(), value)
    return overrides


def selected_vertex_adc(env, *, home=None):
    for key in ("GOOGLE_APPLICATION_CREDENTIALS", "google_application_credentials"):
        if value := env.get(key):
            return Path(value)
    if home := env.get("HOME") or home:
        default = Path(home) / ".config/gcloud/application_default_credentials.json"
        if default.exists():
            return default
    return None


def check_vertex_account(credentials, participant, *, client_options=None, optional=False, allow_executables=False):
    if credentials.get("type") == "external_account" and client_options:
        # GoogleAuth.fromJSON overlays these options on a direct external
        # account. Its recursive impersonation call only passes source_credentials.
        credentials = credentials | client_options
    else:
        while credentials.get("type") == "impersonated_service_account":
            credentials = credentials["source_credentials"]
    if credentials.get("type") != "external_account":
        return
    # Code Assist tries its next candidate when the SDK cannot construct
    # this client. The SDK parses its audience as a string.
    if optional and not isinstance(credentials.get("audience"), str):
        return
    source = credentials.get("credential_source")
    if source is None:
        source = credentials["credentialSource"]
    elif source.get("environment_id"):
        return  # The SDK selects its AWS client before considering other fields.
    elif executable := source.get("executable"):
        if optional and (not allow_executables or not executable.get("command")):
            return  # Code Assist can move on when this candidate cannot run.
        # An absolute command can read relative inputs or use an output_file
        # from the caller's directory. An expired cache also runs the helper.
        raise ParticipantError(f"Vertex executable credentials depend on the calling directory. Use --manual {participant}.")
    subject = source.get("file")
    if subject and not os.path.isabs(subject):
        raise ParticipantError(f"Use an absolute Vertex subject token path or use --manual {participant}.")


def check_vertex_adc(path, participant, *, client_options=None, optional=False, allow_executables=False):
    """Check selected subject token sources before the Google SDK changes cwd."""
    try:
        if not path.is_file():
            raise OSError
        check_vertex_account(json.loads(path.read_bytes()), participant, client_options=client_options, optional=optional,
                             allow_executables=allow_executables)
    except (OSError, UnicodeError, json.JSONDecodeError, AttributeError, TypeError, KeyError, RecursionError):
        if not optional:
            raise ParticipantError(f"Cannot read the selected Vertex credential file. Use --manual {participant}.") from None


def cwd_dependent_aws_profiles(paths):
    """Check effective INI profiles in SDK order: config file, then credentials file."""
    profiles = {}
    try:
        for index, path in enumerate(paths):
            try:
                lines = path.read_text(encoding="utf-8-sig").split("\n")
            except FileNotFoundError:
                continue
            profile = None
            subsection = None
            for raw in lines:
                line = re.split(r"(?:^|\s)[;#]", raw, maxsplit=1)[0].strip()
                if line.startswith("[") and line.endswith("]"):
                    name = line[1:-1]
                    section = re.fullmatch(r"""([\w-]+)\s(["']?)([\w@+.%:/-]+)\2""", name, re.ASCII)
                    if section:
                        name = section[1] + "." + section[3]
                    # The config loader accepts [default] and [profile NAME].
                    # Credentials use bare section names. Keys are case-sensitive.
                    profile = (name if index or name == "default" else
                               name.removeprefix("profile.") if name.startswith("profile.") else None)
                    continue
                key, separator, value = line.partition("=")
                if profile and separator and key.strip():
                    if not value.strip():
                        subsection = key.strip()
                    else:
                        if raw == raw.lstrip():
                            subsection = None
                        if not subsection and key.strip() in ("aws_access_key_id", "aws_secret_access_key",
                                "role_arn", "source_profile", "credential_source", "credential_process",
                                "web_identity_token_file"):
                            profiles.setdefault(profile, {})[key.strip()] = value.strip()
    except (OSError, UnicodeError):
        return None
    static = {name for name, entry in profiles.items()
              if entry.get("aws_access_key_id") and entry.get("aws_secret_access_key")}
    dependent = set()
    consumers = {}
    for name, entry in profiles.items():
        source = entry.get("source_profile")
        assumes_role = entry.get("role_arn") and bool(source) != bool(entry.get("credential_source"))
        if name in static and not assumes_role:
            continue  # A complete static signer precedes a process or web identity source.
        token = entry.get("web_identity_token_file")
        if entry.get("credential_process") or (token and not os.path.isabs(token)):
            dependent.add(name)
        if source and source not in static:
            # Inside an assume-role chain, even a source with its own role uses
            # its static signer first. Only follow sources that need resolution.
            consumers.setdefault(source, set()).add(name)
    pending = list(dependent)
    while pending:
        for profile in consumers.get(pending.pop(), ()):
            if profile not in dependent:
                dependent.add(profile)
                pending.append(profile)
    return dependent


def native_settings(path, encoding="utf-8", *, trailing_commas=False):
    # Match complete JSON strings before removing comments so values such as
    # URLs and comment-like strings survive.
    string = r'"(?:[^"\\]|\\.)*"'
    tokens = string + r'|//[^\r\n]*|/\*[\s\S]*?\*/'
    clean = re.sub(tokens, lambda m: m[0] if m[0][0] == '"' else re.sub(r'[^\r\n]', ' ', m[0]),
                   path.read_text(encoding=encoding))
    if trailing_commas:
        clean = re.sub(string + r'|,(?=\s*[}\]])', lambda m: '' if m[0] == ',' else m[0], clean)
    return json.loads(clean)


def jsonl_events(raw):
    # U+0085, U+2028 and U+2029 are valid inside JSON strings. Only LF frames a record.
    for line in raw.split("\n"):
        if line.strip(" \t\r"):
            event = json.loads(line)
            if not isinstance(event, dict):
                raise ParticipantError("Expected a JSON object in participant output")
            yield event


def scratch_directory(prefix):
    # The coordinator runs in the project. A nested invocation may also have an
    # enclosing checkout above it. Never inherit a project-local TMPDIR.
    project = Path.cwd().resolve()
    for base in (Path("/tmp").resolve(), Path("/var/tmp").resolve()):
        if base.is_relative_to(project) or any((p / ".git").exists() for p in (base, *base.parents)):
            continue
        try:
            return tempfile.TemporaryDirectory(prefix=prefix, dir=base)
        except OSError:
            # Either system directory can be absent, read-only, or full.
            continue
    raise ParticipantError("No writable system scratch directory outside the project")


def kill_group(pid):
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


class ActiveProcesses:
    def __init__(self):
        self.groups = set()
        self.signal = None

    def terminate(self, number, frame):
        # Do not raise from the handler: a native process might already exist
        # while its Popen constructor has yet to return a PID to register.
        self.signal = number
        for pid in self.groups.copy():
            kill_group(pid)

    def check(self):
        if self.signal is not None:
            raise SystemExit(128 + self.signal)


_active = None


@contextmanager
def cancel_on_termination():
    """Arm in the coordinator's main thread before starting concurrent probes."""
    global _active
    if _active is not None:
        yield _active
        return
    active = ActiveProcesses()
    previous = {}
    try:
        for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            previous[number] = signal.signal(number, active.terminate)
        _active = active
        yield active
    finally:
        _active = None
        for number, handler in previous.items():
            signal.signal(number, handler)
        active.check()


def coordinator_search_path(env):
    """Keep PATH lookup (including an empty entry) relative to the launching project."""
    origin = os.getcwd()
    return os.pathsep.join(os.path.join(origin, directory) for directory in os.get_exec_path(env))


def drain_queued_output(pipes, retained):
    # A second pipe can already contain diagnostics when the first overflows.
    # An inherited writer may keep it open even after the process group stops.
    for key in pipes.get_map().values():
        if key.events != selectors.EVENT_READ:
            continue
        name, target = key.data
        room = MAX_STREAM_BYTES - retained[name]
        os.set_blocking(key.fd, False)
        while room:
            try:
                chunk = os.read(key.fd, min(room, 64 * 1024))
            except BlockingIOError:
                break
            if not chunk:
                break
            target.write(chunk)
            room -= len(chunk)
        target.flush()


def capture_output(child, data, stdout, stderr, timeout, active):
    deadline = None if timeout is None else time.monotonic() + timeout
    pending = memoryview(data)
    with selectors.DefaultSelector() as pipes:
        if pending:
            pipes.register(child.stdin, selectors.EVENT_WRITE)
        else:
            child.stdin.close()
        retained = {"stdout": 0, "stderr": 0}
        for name, pipe, target in (("stdout", child.stdout, stdout), ("stderr", child.stderr, stderr)):
            if pipe is not None:
                pipes.register(pipe, selectors.EVENT_READ, (name, target))
        while pipes.get_map():
            active.check()
            # Check for cancellation even if a process outside the group
            # still holds an inherited pipe open after the group is killed.
            poll_interval = 1
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(child.args, timeout)
                poll_interval = min(poll_interval, remaining)
            for key, _ in pipes.select(poll_interval):
                if key.fileobj is child.stdin:
                    try:
                        # A writable pipe accepts PIPE_BUF bytes without blocking.
                        written = os.write(key.fd, pending[:select.PIPE_BUF])
                        pending = pending[written:]
                    except BrokenPipeError:
                        pass
                    else:
                        if pending:
                            continue
                elif chunk := os.read(key.fd, 64 * 1024):
                    name, target = key.data
                    room = MAX_STREAM_BYTES - retained[name]
                    prefix = chunk[:room]
                    target.write(prefix)
                    target.flush()
                    retained[name] += len(prefix)
                    if len(chunk) > room:
                        kill_group(child.pid)
                        drain_queued_output(pipes, retained)
                        raise ParticipantError(f"{name} exceeded {MAX_STREAM_BYTES:,} bytes")
                    continue
                pipes.unregister(key.fileobj)
                key.fileobj.close()
    wait_timeout = None if deadline is None else max(0, deadline - time.monotonic())
    return child.wait(timeout=wait_timeout)


def execute(argv, work, env, data, stdout, stderr, timeout):
    work = str(Path(work).resolve())
    env = dict(env)
    env["PATH"] = coordinator_search_path(env)
    ca_bundle = env.get("NODE_EXTRA_CA_CERTS")
    if ca_bundle and not os.path.isabs(ca_bundle):
        env["NODE_EXTRA_CA_CERTS"] = os.path.join(os.getcwd(), ca_bundle)
    for key in ("OLDPWD", "INIT_CWD", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        env.pop(key, None)
    env.update(PWD=work, TMPDIR=work, TEMP=work, TMP=work)
    with cancel_on_termination() as active:
        active.check()
        with subprocess.Popen(argv, cwd=work, env=env, stdin=subprocess.PIPE,
                              stdout=subprocess.DEVNULL if stdout == subprocess.DEVNULL else subprocess.PIPE,
                              stderr=subprocess.DEVNULL if stderr == subprocess.DEVNULL else subprocess.PIPE,
                              start_new_session=True) as child:
            active.groups.add(child.pid)
            try:
                active.check()
                code = capture_output(child, data, stdout, stderr, timeout, active)
                active.check()
            except BaseException:
                kill_group(child.pid)
                child.wait()
                raise
            finally:
                active.groups.discard(child.pid)
            return code


def probe(name, *, manual=False):
    """Check the installed executable's version and options without requesting a model turn."""
    adapter = adapter_for(name)
    binary = shutil.which(adapter.binary, path=coordinator_search_path(os.environ))
    info = dict(available=False, automatic=False, version=None, reason="")
    if not binary:
        return info | {"reason": f"{adapter.binary} is missing from PATH"}
    try:
        with scratch_directory("council-probe-") as work:
            # Even --version and --help initialize local state in some CLIs.
            env = os.environ | (adapter.probe_env(Path(work)) if adapter.probe_env else {})

            def output(args):
                # Some CLIs print help or version to stderr even on success.
                with tempfile.TemporaryFile(dir=work) as stream, tempfile.TemporaryFile(dir=work) as errors:
                    code = execute([binary, *args], work, env, b"", stream, errors, 15)
                    if code:
                        raise ParticipantError(f"{adapter.binary} {' '.join(args)} exited {code}")
                    stream.seek(0)
                    output_bytes = stream.read(1024 * 1024).strip()
                    if not output_bytes:
                        errors.seek(0)
                        output_bytes = errors.read(1024 * 1024).strip()
                    return output_bytes.decode(errors="replace")

            version = output(adapter.version_args)
            help_text = output(adapter.help_args)
            version_line = next((line.strip() for line in version.splitlines()
                                 if re.search(r"\bv?\d+\.\d+", line)), None)
            if not version_line or not help_text:
                raise ParticipantError(f"{adapter.binary} returned no identifiable version or help output")
            info.update(available=True, version=version_line)
            if manual:
                return info | {"reason": "Manual relay selected."}
            if adapter.prepare is None:
                return info | {"reason": adapter.manual_reason}
            missing = [flag for flag in adapter.required_flags
                       if not re.search(r"(?<![\w-])" + re.escape(flag) + r"(?![\w-])", help_text)]
            if missing:
                return info | {"reason": f"installed help lacks {', '.join(missing)}"}
            adapter.check_automatic(Path(work))
            return info | {"automatic": True}
    except (UnicodeError, json.JSONDecodeError):
        return info | {"reason": f"Cannot decode {name} configuration. Use --manual {name} for packet exchange."}
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
        return info | {"reason": str(exc)}


def run_participant(name, prompt, artifacts, timeout=None, *, before_dispatch=None):
    """Capture the reply and diagnostics for a turn, with an optional caller-supplied deadline."""
    adapter = adapter_for(name)
    artifacts = Path(artifacts)
    artifacts.mkdir(mode=0o700)
    stdout_path = artifacts / "stdout"
    stderr_path = artifacts / "stderr"
    if not adapter.prepare:
        raise ParticipantError(f"{name} requires manual packet exchange: {adapter.manual_reason}")
    binary = shutil.which(adapter.binary, path=coordinator_search_path(os.environ))
    if not binary:
        raise ParticipantError(f"{adapter.binary} is missing from PATH")
    deadline = None if timeout is None else time.monotonic() + timeout
    try:
        with scratch_directory("council-turn-") as temp:
            work = Path(temp)
            invocation = adapter.prepare(prompt, work)
            if invocation.argv[0] != adapter.binary:
                raise ParticipantError(f"Unexpected executable in {name} invocation")
            env = os.environ | invocation.env | {"DEVBOX_COUNCIL_PARTICIPANT": "1"}
            data = invocation.stdin.encode() if invocation.stdin is not None else b""
            with invocation.during_call():
                with stdout_path.open("xb") as stdout, stderr_path.open("xb") as stderr:
                    remaining = None
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(adapter.binary, timeout)
                    if before_dispatch is not None:
                        before_dispatch()
                    code = execute([*adapter.driver, binary, *invocation.argv[1:]], work, env,
                                   data, stdout, stderr, remaining)
                if code:
                    raise ParticipantError(f"{name} exited {code}; inspect {stdout_path} and {stderr_path}")
            with stdout_path.open(encoding="utf-8", newline="") as stream:
                raw = stream.read()
            reply = adapter.decode(raw, work) if adapter.decode else raw
            if not isinstance(reply, str) or not reply.strip():
                raise ParticipantError(f"{name} returned an empty response")
            return reply.strip()
    except subprocess.TimeoutExpired:
        if timeout is None:
            raise ParticipantError(f"A transport subprocess for {name} timed out. Inspect {artifacts}.") from None
        raise ParticipantError(f"{name} timed out after {timeout}s; inspect {artifacts}") from None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ParticipantError(f"{name}: {exc} (call records: {artifacts})") from exc
