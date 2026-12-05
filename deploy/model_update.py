"""Promote tested model revisions using the installed, operator-pinned API adapter."""
import argparse
import fcntl
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time

ROOT = Path("/opt/sondaml-api")
WORK = Path("/run/sondaml-update-work")
BUILDER = "sondaml-build"
UNIT = "sondaml-api.service"
PUBLIC = "https://azure.s53m.com/sondaml/v1/predict"
HEALTH = "http://127.0.0.1:8098/health"
MAX_ENGINE = 64 << 20


class UpdateError(RuntimeError):
    pass


class TransientProbeError(UpdateError):
    pass


def identifier(value, size):
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{%d}" % size, value):
        raise UpdateError("Invalid release identifier")
    return value


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_json(path, data):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".model-state-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
        sync_dir(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def read_json(path):
    with path.open(encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise UpdateError(f"Invalid record in {path}")
    return data


BUILD_PHASES = ("prepare", "prepare-rehearsal", "test", "compile", "sealed")


def worker_command(args, work=None, sealed=None):
    """Expose one writable phase directory; share source and sealed artifacts read-only."""
    phase = args[0]
    if phase not in ("manifest", *BUILD_PHASES):
        raise UpdateError("Invalid build phase")
    cmd = ["systemd-run", "--quiet", "--wait", "--collect", "--pipe", "--service-type=exec",
           "--uid=" + BUILDER, "--gid=" + BUILDER]
    props = ["NoNewPrivileges=yes", "CapabilityBoundingSet=", "PrivateDevices=yes",
             "ProtectSystem=strict", "ProtectHome=yes", "ProtectKernelTunables=yes",
             "ProtectControlGroups=yes", "ProtectKernelModules=yes", "RestrictNamespaces=yes",
             "RestrictSUIDSGID=yes", "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
             "InaccessiblePaths=-/run/dbus -/run/systemd/private -/run/user -/dev/shm",
             "ReadOnlyPaths=/tmp /var/tmp", "CPUQuota=75%", "Nice=15", "IOWeight=10",
             "MemoryMax=1700M", "MemorySwapMax=0", "TasksMax=128", "UMask=0077",
             "KillMode=control-group", "TimeoutStopSec=5s",
             "RuntimeMaxSec=" + {"manifest": "20s", "test": "12min"}.get(phase, "8min")]
    env = ["PATH=/opt/sondaml-api/toolchain/bin:/usr/bin:/bin", "GOTOOLCHAIN=local",
           "GOMAXPROCS=2", "PYTHONDONTWRITEBYTECODE=1"]
    if work is not None:
        if work.parent != WORK or not re.fullmatch(r"job-update-[a-zA-Z0-9_-]+", work.name):
            raise UpdateError("Invalid build scratch path")
        writable = work / ("prepare" if phase == "prepare-rehearsal" else phase)
        cmd.append("--unit=sondaml-model-" + work.name + "-" + phase + ".service")
        props.append("ReadWritePaths=" + str(writable))
        env += ["HOME=" + str(writable), "TMPDIR=" + str(writable)]
        if phase in ("test", "compile", "sealed"):
            props += ["PrivateNetwork=yes", "BindReadOnlyPaths=" + str(work / "prepare")]
        if phase == "sealed":
            if sealed is None or not sealed.is_absolute() or sealed.is_symlink() or not sealed.is_file():
                raise UpdateError("Missing sealed release binary")
            props.append(f"BindReadOnlyPaths={sealed}:{work / 'sealed-engine'}")
    cmd += ["--property=" + p for p in props] + ["--setenv=" + var for var in env]
    return cmd + ["/usr/bin/python3", "-I", str(ROOT / "updater/deploy/model_worker.py"), *args]


def import_binary(work, destination, uid):
    """Only import a single regular, single-link builder file after its unit exits."""
    directory = os.open(work, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open("sondaml-engine", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    finally:
        os.close(directory)
    with os.fdopen(fd, "rb") as source:
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != uid or before.st_nlink != 1
                or not 0 < before.st_size <= MAX_ENGINE):
            raise UpdateError("Invalid worker artifact")
        remaining = before.st_size
        with destination.open("xb") as target:
            while remaining:
                chunk = source.read(min(remaining, 1024 * 1024))
                if not chunk:
                    raise UpdateError("Truncated worker artifact")
                target.write(chunk)
                remaining -= len(chunk)
            after = os.fstat(fd)
            if source.read(1) or after.st_ctime_ns != before.st_ctime_ns:
                raise UpdateError("Worker artifact changed during import")
            os.fchmod(target.fileno(), 0o755)
            target.flush()
            os.fsync(target.fileno())


class System:
    def verify_installation(self, *, verify_compiler=False):
        # The manual retry runs outside systemd. Enforce the generation receipt
        # under the same lock as the cutover, including for direct invocation.
        path = Path(__file__).with_name("model_install.py")
        spec = importlib.util.spec_from_file_location("sondaml_installed_policy", path)
        policy = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(policy)
        try:
            policy.ensure_ready(ROOT, policy.UNITS, verify_compiler=verify_compiler)
        except policy.InstallError as exc:
            raise UpdateError(str(exc)) from exc

    def manifest(self):
        result = subprocess.run(worker_command(["manifest"]), check=True,
                                stdout=subprocess.PIPE, timeout=35)
        return identifier(result.stdout.decode("ascii").strip(), 40)

    def cleanup_work(self):
        # The updater lock excludes another coordinator; an orphaned systemd
        # unit may still be completing a bounded phase after a coordinator crash.
        fs = subprocess.check_output(["findmnt", "-n", "-o", "FSTYPE", "--mountpoint", WORK],
                                     text=True, timeout=5).strip()
        if fs != "tmpfs" or shutil.disk_usage(WORK).total > (1536 << 20):
            raise UpdateError("Capped build tmpfs is unavailable")
        # A v9 worker might still own a job after the upgrade, and a
        # coordinator crash may have removed its directory before it exits.
        live = subprocess.check_output(
            ["systemctl", "list-units", "--state=active,activating,reloading,deactivating",
             "--plain", "--no-legend", "--no-pager", "sondaml-model-job-*.service",
             "sondaml-v9-rehearse-*.service"], text=True, timeout=5)
        busy = bool(live.strip())
        for path in WORK.glob("job-update-*"):
            if not re.fullmatch(r"job-update-[a-zA-Z0-9_-]+", path.name) or path.is_symlink():
                continue
            states = [subprocess.check_output(
                ["systemctl", "show", "-p", "ActiveState", "--value",
                 f"sondaml-model-{path.name}-{phase}.service"], text=True, timeout=5).strip()
                for phase in (*BUILD_PHASES, "verify")]
            if all(state in ("inactive", "failed") for state in states):
                shutil.rmtree(path)
            else:
                busy = True
        return busy

    def build(self, old, target, destination):
        return self._build(old, target, destination, rehearsal=False)

    def rehearse(self, active, destination):
        """Use all production build and verification phases without a service switch."""
        return self._build(active, active, destination, rehearsal=True)

    def _build(self, old, target, destination, *, rehearsal):
        # Also serializes a manually invoked rehearsal with the normal timer.
        with (ROOT / ".model-build.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if self.cleanup_work():
                raise UpdateError("A previous model worker is still running; defer this build")
            if shutil.disk_usage(WORK).free < (768 << 20):
                raise UpdateError("Insufficient free capped scratch space")
            if shutil.disk_usage(destination.parent).free < (512 << 20):
                raise UpdateError("Insufficient release disk space")
            user = pwd.getpwnam(BUILDER)
            job = Path(tempfile.mkdtemp(dir=WORK, prefix="job-update-"))
            job.chmod(0o711)  # root owns the parent; worker may traverse into its assigned phase.
            try:
                return self._stages(job, old, target, destination, user, rehearsal)
            finally:
                # A timed-out systemd-run client need not have killed the unit.
                # Preserve a still-active job and reject further builds until it exits.
                self.cleanup_work()

    @staticmethod
    def _stages(job, old, target, destination, user, rehearsal):
        prepared = job / "prepare"
        for phase in ("prepare-rehearsal" if rehearsal else "prepare", "test", "compile", "sealed"):
            writable = prepared if phase.startswith("prepare") else job / phase
            writable.mkdir(mode=0o700)
            os.chown(writable, user.pw_uid, user.pw_gid)
            if phase.startswith("prepare"):
                args = [phase, old, target, str(prepared)]
            else:
                args = [phase, target, str(writable), str(prepared)]
            sealed = None
            if phase == "sealed":
                sealed = destination.resolve(strict=True)
                if sealed.stat().st_uid != 0 or sealed.stat().st_mode & 0o222:
                    raise UpdateError("Verification requires a sealed root-owned executable")
                expected = digest(sealed)
                args.append(expected)
                # The builder cannot traverse root-private staging. Expose that
                # same inode, read-only, at a root-owned sandbox mount point.
                (job / "sealed-engine").touch(mode=0o444)
            subprocess.run(worker_command(args, job, sealed), check=True, timeout=750)
            if phase == "test":
                shutil.rmtree(writable)  # no test outputs or compiler caches can enter final build
            elif phase == "compile":
                import_binary(writable, destination, user.pw_uid)
                destination.chmod(0o555)
                with destination.open("rb") as f:
                    os.fsync(f.fileno())
                shutil.rmtree(writable)
            elif phase == "sealed":
                if digest(destination) != expected:
                    raise UpdateError("Sealed engine changed during verification")
                return expected

    def service(self, action):
        subprocess.run(["systemctl", action, UNIT], check=True, timeout=45)

    def verify_local(self, revision):
        pid = subprocess.check_output(["systemctl", "show", UNIT, "-p", "MainPID", "--value"],
                                      text=True, timeout=2).strip()
        if not pid.isdecimal() or pid == "0":
            raise UpdateError("API has no running main process")
        actual = Path("/proc", pid, "exe").resolve(strict=True)
        if actual != (ROOT / "current/sondaml-engine").resolve(strict=True):
            raise UpdateError("API process and active release disagree")
        data = self.http(HEALTH)
        if data.get("ok") is not True or data.get("upstream_revision") != revision:
            raise UpdateError("API health revision mismatch")

    @staticmethod
    def http(url, pair=None, timeout=3):
        command = ["curl", "--silent", "--show-error", "--noproxy", "*",
                   "--max-time", str(timeout), "--max-filesize", "131072", "--proto",
                   "=https" if url == PUBLIC else "=http", "--write-out", "\n%{http_code}"]
        if pair:
            command += ["-H", "Content-Type: application/json", "--data-binary",
                        json.dumps({"pairs": [pair]})]
        result = subprocess.run([*command, url], stdout=subprocess.PIPE, timeout=timeout+1)
        if result.returncode in (6, 7, 28, 52, 55, 56):
            raise TransientProbeError(f"Temporary connection error (curl {result.returncode})")
        result.check_returncode()
        raw, _, code = result.stdout.rpartition(b"\n")
        if code in (b"408", b"429", b"500", b"502", b"503", b"504"):
            raise TransientProbeError(f"Temporary HTTP {code.decode()}")
        if code != b"200":
            raise UpdateError(f"Unexpected health/prediction HTTP status {code!r}")
        return json.loads(raw)

    def verify_public(self, revision):
        # The API can legitimately spend 90s serving two existing requests.
        # The 429 on a probe in that window cannot establish a broken release.
        deadline = time.monotonic() + 100
        pair = dict(tx="A1", rx="B2", tx_grid="JN86CQ", rx_grid="FN21RE", band="20m", mode="CW")
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise UpdateError("Public verification deadline expired")
            try:
                data = self.http(PUBLIC, pair, timeout=min(10, remaining))
                break
            except (TransientProbeError, subprocess.TimeoutExpired) as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise UpdateError("Public verification deadline expired") from exc
                time.sleep(min(2, remaining))
        rows = data.get("results", [])
        if data.get("upstream_revision") != revision or len(rows) != 1 or rows[0].get("error"):
            raise UpdateError("Public prediction or revision check failed")
        predictions = rows[0].get("predictions", [])
        if len(predictions) != 1:
            raise UpdateError("Unexpected public prediction count")
        p = predictions[0]
        if (p.get("band") != "20m" or not math.isfinite(p["snr_total_db"])
                or not math.isfinite(p["sigma_total_db"]) or p["sigma_total_db"] <= 0
                or p.get("weather_id") not in data.get("weather", {})):
            raise UpdateError("Public prediction is incomplete")


class Controller:
    def __init__(self, root, ops):
        self.root, self.ops = root, ops
        self.releases = root / "releases"
        self.current = root / "current"
        self.journal = root / "model-update-transaction.json"
        self.retain = root / "model-update-previous.json"
        self.failures = root / "model-update-failures"

    def load_policy(self):
        policy = read_json(self.root / "updater/adapter.json")
        self.adapter = identifier(policy["adapter_revision"], 40)
        self.initial = identifier(policy["initial_release"], 64)

    def release(self, name):
        if not hasattr(self, "adapter"):
            self.load_policy()
        path = self.releases / identifier(name, 64)
        if path.is_symlink() or not path.is_dir():
            raise UpdateError(f"Missing release directory {name}")
        exe = path / "sondaml-engine"
        if exe.is_symlink() or not exe.is_file() or digest(exe) != name:
            raise UpdateError("Release executable and directory digest disagree")
        if name != self.initial and read_json(path / "model-update.json").get("adapter_revision") != self.adapter:
            raise UpdateError("Active release has a different adapter; manual update required")
        client = path / "client"
        if client.is_symlink() or not client.is_dir():
            raise UpdateError("Invalid release client directory")
        for helper in ("archive_weather.py", "api_archive.py"):
            src = client / helper
            if src.is_symlink() or not src.is_file() or digest(src) != digest(self.root / "updater/client" / helper):
                raise UpdateError(f"Release and pinned {helper} disagree")
        return identifier(read_json(path / "tested-model.json")["upstream_revision"], 40)

    def active(self):
        if not self.current.is_symlink():
            raise UpdateError("Active release link is missing")
        path = self.current.resolve(strict=True)
        if path.parent != self.releases:
            raise UpdateError("Active link points outside releases")
        return path.name

    def switch(self, name):
        link = self.root / ".next-model-release"
        link.unlink(missing_ok=True)
        link.symlink_to(self.releases / identifier(name, 64))
        os.replace(link, self.current)
        sync_dir(self.root)

    def stage(self, old, target):
        with tempfile.TemporaryDirectory(dir=self.releases, prefix=".model-stage-") as tmp:
            stage = Path(tmp) / "release"
            stage.mkdir(mode=0o755)
            executable = stage / "sondaml-engine"
            self.ops.build(old, target, executable)
            name = digest(executable)
            dest = self.releases / name
            if dest.exists():
                if self.release(name) != target:
                    raise UpdateError("Staged binary collides with existing release")
                return name
            client = stage / "client"
            client.mkdir(mode=0o755)
            for helper in ("archive_weather.py", "api_archive.py"):
                pinned = self.root / "updater/client" / helper
                shutil.copyfile(pinned, client / helper)
                os.chmod(client / helper, 0o644)
                with (client / helper).open("rb") as f:
                    os.fsync(f.fileno())
            atomic_json(stage / "tested-model.json", {"upstream_revision": target})
            os.chmod(stage / "tested-model.json", 0o644)
            atomic_json(stage / "model-update.json", {"adapter_revision": self.adapter})
            # Service must traverse both directories under restrictive service umasks.
            os.chmod(stage, 0o755)
            os.chmod(client, 0o755)
            sync_dir(client)
            sync_dir(stage)
            os.rename(stage, dest)
            sync_dir(self.releases)
            return name

    def wait_local(self, revision):
        deadline = time.monotonic() + 15
        while True:
            try:
                self.ops.verify_local(revision)
                return
            except (OSError, ValueError, UpdateError, subprocess.SubprocessError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.5)

    def verify(self, revision):
        self.wait_local(revision)
        self.ops.verify_public(revision)

    def clear_journal(self):
        self.journal.unlink()
        sync_dir(self.root)

    def failure_path(self, target):
        return self.failures / f"{self.adapter}-{identifier(target, 40)}.json"

    def checked_failure(self, record, target):
        stamp = record["failed_at"]
        if (record["adapter_revision"] != self.adapter or record["upstream_revision"] != target
                or type(record["failed_cutovers"]) is not int or record["failed_cutovers"] < 1
                or type(stamp) not in (int, float) or not math.isfinite(stamp) or stamp < 0
                or not isinstance(record["stage"], str) or not isinstance(record["reason"], str)):
            raise UpdateError("Invalid cutover failure record")
        return record

    def retry_state(self, target):
        path = self.failure_path(target)
        if path.exists():
            return self.checked_failure(read_json(path), target)
        return None

    @staticmethod
    def failure_reason(exc):
        # Persist only trusted diagnostic categories. External program output,
        # response bodies and paths can contain private information.
        if isinstance(exc, UpdateError) and str(exc) in (
                "Public verification deadline expired", "Public prediction or revision check failed",
                "Unexpected public prediction count", "Public prediction is incomplete",
                "API has no running main process", "API process and active release disagree",
                "API health revision mismatch"):
            return str(exc)
        if isinstance(exc, subprocess.CalledProcessError):
            return f"process exited with status {exc.returncode}"
        if isinstance(exc, subprocess.TimeoutExpired):
            return "timed out waiting for subprocess"
        if isinstance(exc, OSError) and exc.errno is not None:
            return f"operating system error {exc.errno}"
        return type(exc).__name__

    def record_failure(self, tx):
        failure = tx.get("failure")
        if failure is None:
            return
        target = identifier(tx["upstream_revision"], 40)
        self.checked_failure(failure, target)
        if failure["failed_cutovers"] != tx["attempt"]:
            raise UpdateError("Inconsistent cutover failure count")
        self.failures.mkdir(mode=0o700, exist_ok=True)
        sync_dir(self.root)
        # Replacing the complete reserved attempt record is idempotent even
        # after a crash between this write and clearing the transaction.
        atomic_json(self.failure_path(target), failure)

    def restore(self, boot=False, stage="cutover", reason="interrupted after selection"):
        tx = read_json(self.journal)
        previous, candidate = tx["previous"], identifier(tx["candidate"], 64)
        retained = tx["retained_before"]
        if retained is not None:
            identifier(retained, 64)
        if previous == candidate:
            raise UpdateError("Rollback requires two distinct releases")
        revision = self.release(previous)
        current = self.active()
        if current not in (previous, candidate):
            raise UpdateError("Unexpected active link during rollback; transaction retained")
        if "version" in tx:
            if (tx["version"] != 2 or tx["adapter_revision"] != self.adapter
                    or type(tx["attempt"]) is not int or tx["attempt"] < 1):
                raise UpdateError("Invalid cutover transaction")
            target = identifier(tx["upstream_revision"], 40)
            if "failure" in tx:
                self.checked_failure(tx["failure"], target)
                if tx["failure"]["failed_cutovers"] != tx["attempt"]:
                    raise UpdateError("Invalid reserved failure attempt")
            elif current == candidate:
                # current is the durable point of selection. Save this evidence
                # before changing the link, including on early boot.
                tx["failure"] = dict(adapter_revision=self.adapter, upstream_revision=target,
                                     failed_cutovers=tx["attempt"], failed_at=time.time(),
                                     stage=stage, reason=reason)
                atomic_json(self.journal, tx)
        elif set(tx) != {"previous", "candidate", "retained_before"}:
            raise UpdateError("Unrecognised legacy cutover transaction")
        if boot:
            # The normal API unit starts only after this pre-service oneshot.
            self.switch(previous)
            return "previous release selected for boot; health verification pending"
        unhealthy = True
        if self.active() == previous:
            try:
                self.ops.verify_local(revision)
                unhealthy = False
            except (UpdateError, OSError, ValueError, subprocess.SubprocessError):
                pass
        if unhealthy:
            self.ops.service("stop")
            self.switch(previous)
            self.ops.service("start")
        self.verify(revision)
        # A crash can occur between recording a new fallback and clearing
        # the transaction. Restore the prior retention record in that case.
        if retained is None:
            self.retain.unlink(missing_ok=True)
            sync_dir(self.root)
        else:
            atomic_json(self.retain, {"release": retained})
        self.record_failure(tx)
        self.clear_journal()
        return "restored and verified previous release " + revision

    def cleanup(self, keep):
        for path in self.releases.iterdir():
            # Only updater-created releases bearing our adapter marker are ours.
            if path.name in keep or path.is_symlink():
                continue
            if path.name.startswith(".model-stage-") and path.is_dir():
                shutil.rmtree(path)
            elif re.fullmatch("[a-f0-9]{64}", path.name) and (path / "model-update.json").is_file():
                if read_json(path / "model-update.json").get("adapter_revision") == self.adapter:
                    shutil.rmtree(path)

    def run(self, action, retry_target=None):
        with (self.root / ".model-update.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            pending = self.journal.exists()
            if not pending and action in ("repair", "recover-boot"):
                return "no pending model transaction"
            self.load_policy()
            if pending:
                return self.restore(boot=action == "recover-boot")
            if action not in ("update", "retry"):
                raise UpdateError("Unknown coordinator action")
            self.ops.verify_installation()
            self.ops.cleanup_work()
            active = self.active()
            old = self.release(active)
            self.ops.verify_local(old)
            target = identifier(self.ops.manifest(), 40)
            manual = action == "retry"
            if manual and identifier(retry_target, 40) != target:
                raise UpdateError("Manual retry requires the currently tested upstream revision")
            if old == target:
                return "up to date " + old
            failure = self.retry_state(target)
            if manual and not failure:
                raise UpdateError("No failed cutover to retry for this revision and adapter")
            attempts = failure["failed_cutovers"] if failure else 0
            if failure and not manual:
                if attempts >= 2:
                    return f"held {target} after {attempts} failed cutovers; operator retry required"
                retry_at = failure["failed_at"] + 6 * 3600
                if time.time() < retry_at:
                    return f"cooldown {target} until {time.strftime('%Y-%m-%d %H:%M:%SZ', time.gmtime(retry_at))}"
            retained = identifier(read_json(self.retain)["release"], 64) if self.retain.exists() else None
            keep = {active, retained}
            self.cleanup(keep)
            self.ops.verify_installation(verify_compiler=True)
            candidate = self.stage(old, target)
            if (self.active() != active or self.release(active) != old or self.release(candidate) != target
                    or self.ops.manifest() != target):
                raise UpdateError("Active release or tested manifest changed during build")
            self.ops.verify_local(old)
            # Reserve the next attempt in the journal. Only actual selection
            # charges it; interrupted repairs replay the same reserved count.
            atomic_json(self.journal, {"version": 2, "previous": active, "candidate": candidate,
                                       "retained_before": retained, "adapter_revision": self.adapter,
                                       "upstream_revision": target, "attempt": attempts + 1})
            stage = "select candidate"
            try:
                self.ops.service("stop")
                self.switch(candidate)
                stage = "start candidate"
                self.ops.service("start")
                stage = "local health"
                self.wait_local(target)
                stage = "public prediction"
                self.ops.verify_public(target)
                stage = "commit release"
                atomic_json(self.retain, {"release": active})
                if failure:
                    self.failure_path(target).unlink()
                    sync_dir(self.failures)
                self.clear_journal()
            except Exception as exc:
                # Stage plus exception category is useful without persisting
                # backend responses, URLs with credentials, or command output.
                self.restore(stage=stage, reason=self.failure_reason(exc))
                raise
            try:
                self.cleanup({active, candidate})
            except (OSError, ValueError) as exc:
                print(f"Release active; cleanup deferred: {exc}", file=sys.stderr)
            return "activated and verified " + target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["update", "recover-boot", "repair", "retry"])
    parser.add_argument("revision", nargs="?", help="full currently tested revision for explicit retry")
    args = parser.parse_args()
    if (args.action == "retry") != (args.revision is not None):
        parser.error("retry requires one full revision; other actions take no revision")
    if os.geteuid() != 0:
        raise SystemExit("Coordinator requires the systemd service identity")
    try:
        print(Controller(ROOT, System()).run(args.action, args.revision), flush=True)
    except (OSError, ValueError, KeyError, UpdateError, subprocess.SubprocessError) as exc:
        print(f"Model {args.action} failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
