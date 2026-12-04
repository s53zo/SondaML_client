"""Install a tested, source-built SondaML engine and activate it atomically."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[1]
UPSTREAM = "https://github.com/N2WQ/GoCluster.git"
MANIFEST = "https://raw.githubusercontent.com/s53zo/SondaML_client/main/tested-model.json"
SOURCE_PATHS = ("go.mod", "go.sum", "internal/propprior", "internal/solarpath",
                "internal/logutil", "data/config/path_reliability.yaml")
REVISION = re.compile(r"[0-9a-f]{40}")
ARTIFACT = re.compile(r"[0-9a-f]{40}-[0-9a-f]{16}")
EXE = ".exe" if os.name == "nt" else ""


class UpdateError(RuntimeError):
    """The last working installation is still active."""


def home():
    return Path(os.environ.get("SONDAML_HOME") or Path.home() / ".sondaml").expanduser().resolve()


def revision(manifest):
    sha = manifest.get("upstream_revision") if isinstance(manifest, dict) else None
    if not isinstance(sha, str) or not REVISION.fullmatch(sha):
        raise UpdateError("The tested-model manifest contains an invalid Git revision.")
    return sha


def read_state(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (UnicodeError, ValueError) as exc:
        raise UpdateError(f"Invalid state file {path}") from exc


def write_state(path, data):
    fd, filename = tempfile.mkstemp(dir=path.parent, prefix=".state-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(filename, path)
    finally:
        if os.path.exists(filename):
            os.unlink(filename)


@contextmanager
def install_lock(directory):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "install.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                if lock.seek(0, os.SEEK_END) == 0:
                    lock.write(b"0")
                    lock.flush()
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise UpdateError("Another SondaML installation or update is running.") from exc
        yield  # Closing the descriptor releases the lock, including on process exit.


def active_id(directory):
    state = read_state(directory / "active.json")
    identifier = state.get("active") if isinstance(state, dict) else None
    if not isinstance(identifier, str) or not ARTIFACT.fullmatch(identifier):
        raise UpdateError("No valid local engine. Run sondaml install.")
    if not (directory / "engines" / (identifier + EXE)).is_file():
        raise UpdateError("The installed engine is missing. Run sondaml install.")
    return identifier


def engine_path():
    directory = home()
    return str(directory / "engines" / (active_id(directory) + EXE))


def remote_revision(timeout=5):
    # Isolate DNS as well as TLS/HTTP under the same wall-clock limit.
    try:
        proc = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--manifest-worker"],
                              capture_output=True, timeout=timeout, check=True)
        return revision(json.loads(proc.stdout))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise UpdateError("Cannot retrieve the latest tested model manifest from GitHub.") from exc


def update_notice():
    """Only print an advisory for a newer tested engine; never block prediction on failure."""
    try:
        directory = home()
        current = active_id(directory).split("-")[0]
        path = directory / "notice.json"
        cache = read_state(path)
        if not isinstance(cache, dict):
            cache = {}
        now = time.time()
        if now >= cache.get("check_after", 0):
            try:
                latest = remote_revision(timeout=2)
                cache = {"revision": latest, "check_after": now + 86400}
            except UpdateError:
                cache["check_after"] = now + 1800
            write_state(path, cache)
        latest = cache.get("revision")
        if isinstance(latest, str) and REVISION.fullmatch(latest) and latest != current:
            return f"Tested SondaML revision {latest[:12]} is available. Run sondaml update."
    except (UpdateError, OSError, TypeError):
        pass
    return ""


def run(args, cwd, env=None, timeout=300):
    try:
        return subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True,
                              errors="replace", timeout=timeout, check=True).stdout
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()[-2000:]
        raise UpdateError(f"{args[0]} failed: {detail}") from exc
    except subprocess.TimeoutExpired as exc:
        raise UpdateError(f"{args[0]} timed out after {timeout} seconds.") from exc
    except OSError as exc:
        raise UpdateError(f"Cannot run {args[0]}: {exc}") from exc


def git(args, directory):
    return run(["git", *args], directory, {**os.environ, "GIT_TERMINAL_PROMPT": "0"}).strip()


def fetch_source(sha, directory):
    revision({"upstream_revision": sha})
    directory.mkdir()
    git(["init", "-q"], directory)
    git(["remote", "add", "origin", UPSTREAM], directory)
    git(["config", "remote.origin.promisor", "true"], directory)
    git(["config", "remote.origin.partialclonefilter", "blob:none"], directory)
    git(["fetch", "--no-tags", "--depth=1", "--filter=blob:none", "origin", sha], directory)
    if git(["rev-parse", "FETCH_HEAD"], directory) != sha:
        raise UpdateError("Downloaded commit does not match the tested revision.")
    git(["checkout", "FETCH_HEAD", "--", *SOURCE_PATHS], directory)


def adapter_id(sha):
    digest = hashlib.sha256()
    inputs = [*sorted((ROOT / "engine").glob("*.go")), Path(__file__).resolve(),
              ROOT / "ci" / "check_protocol.py", ROOT / "client" / "output_format.py"]
    for path in inputs:
        digest.update(path.relative_to(ROOT).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return sha + "-" + digest.hexdigest()[:16]


def build_engine(sha, upstream, work):
    """Run the same build and verification on the local machine and in isolated CI."""
    adapter = work / "adapter"
    adapter.mkdir()
    for path in (ROOT / "engine").glob("*.go"):
        shutil.copyfile(path, adapter / path.name)
    go_version = re.search(r"^go ([0-9.]+)$", (upstream / "go.mod").read_text(), re.M)
    if not go_version:
        raise UpdateError("Unsupported upstream Go module.")
    # CI mounts the checkout read-only at a different location. Forward slashes
    # and quoting support paths with whitespace on both Windows and Unix.
    target = json.dumps(upstream.resolve().as_posix(), ensure_ascii=False)
    (adapter / "go.mod").write_text(f"module dxcluster/sondamlclient\n\ngo {go_version[1]}\n"
                                    f"require dxcluster v0.0.0\nreplace dxcluster => {target}\n")
    env = {**os.environ, "GOWORK": "off", "CGO_ENABLED": "0", "GOTOOLCHAIN": "local",
           "GOPROXY": "off", "GOFLAGS": "", "SONDAML_UPSTREAM_DIR": str(upstream.resolve())}
    suites = [
        (upstream, ["-run", "^TestGoldenParity1000Vectors$", "./internal/propprior"], "TestGoldenParity1000Vectors"),
        (adapter, ["./..."], "TestAdapterGoldenReference"),
    ]
    for cwd, packages, required in suites:
        events = run(["go", "test", "-json", "-count=1", *packages], cwd, env)
        if not any(item.get("Action") == "pass" and item.get("Test") == required
                   for item in map(json.loads, events.splitlines())):
            raise UpdateError(f"Required reference-vector check {required} did not run.")
    executable = work / ("sondaml-engine" + EXE)
    run(["go", "build", "-trimpath", "-ldflags", "-X main.upstreamRevision=" + sha,
         "-o", str(executable), "."], adapter, env)
    if run([str(executable), "--revision"], work, env, timeout=10).strip() != sha:
        raise UpdateError("Built engine failed revision verification.")
    run([sys.executable, "-B", str(ROOT / "ci" / "check_protocol.py"), str(executable), sha],
        work, env, timeout=30)
    return executable


def install(action):
    directory = home()
    with install_lock(directory):
        try:
            previous = active_id(directory)
        except UpdateError:
            previous = ""
        if action == "update":
            sha = remote_revision()
        elif previous:
            sha = previous.split("-")[0]
        else:
            sha = revision(read_state(ROOT / "tested-model.json"))
        identifier = adapter_id(sha)
        if previous == identifier:
            return sha
        dest = directory / "engines"
        dest.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=directory, prefix="build-") as tmp:
            work = Path(tmp)
            upstream = work / "upstream"
            print(f"Fetching and testing N2WQ/GoCluster {sha[:12]}…", file=sys.stderr)
            fetch_source(sha, upstream)
            binary = build_engine(sha, upstream, work)
            os.replace(binary, dest / (identifier + EXE))
        write_state(directory / "active.json", {"active": identifier, "previous": previous})
        # Activation above is the commit point. Maintenance is advisory, and
        # older executables can remain open on Windows until the next update.
        try:
            for candidate in dest.iterdir():
                candidate_id = candidate.stem if EXE else candidate.name
                if ARTIFACT.fullmatch(candidate_id) and candidate_id not in (identifier, previous):
                    candidate.unlink()
            if action == "update":
                write_state(directory / "notice.json", {"revision": sha, "check_after": time.time() + 86400})
        except OSError:
            pass
        return sha


def command(action):
    try:
        if action == "version":
            sha = active_id(home()).split("-")[0]
        else:
            sha = install(action)
        print(f"Active N2WQ/GoCluster revision {sha}")
        return 0
    except (UpdateError, OSError) as exc:
        print(exc, file=sys.stderr)
        return 1


if __name__ == "__main__" and sys.argv[1:] == ["--manifest-worker"]:
    with urlopen(MANIFEST, timeout=4) as response:
        payload = response.read(4097)
    if len(payload) > 4096:
        raise UpdateError("The model manifest is too large.")
    print(json.dumps({"upstream_revision": revision(json.loads(payload))}))
