"""Resumable installation and generation-bound enablement of the Linux API updater."""

from contextlib import contextmanager
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import pwd
import grp
import re
import shutil
import secrets
import stat
import subprocess
import sys
import tempfile

ROOT = Path("/opt/sondaml-api")
UNITS = Path("/etc/systemd/system")
SRC = Path(__file__).resolve().parents[1]
TIMER = "sondaml-api-model-update.timer"
TOOL = "go1.27.4"
GO_SHA = "7226736c2339719cda28fbf3a54d71aa63bcefe376e98cef00034268dab24840"
GO_BYTES = 70680823
MOUNT = r"run-sondaml\x2dupdate\x2dwork.mount"
DROP = "sondaml-api.service.d/model-recovery.conf"
UNIT_SOURCES = {
    "sondaml-api-model-recover.service": "sondaml-api-model-recover.service",
    "sondaml-api-model-repair.service": "sondaml-api-model-repair.service",
    "sondaml-api-model-update.service": "sondaml-api-model-update.service",
    TIMER: TIMER,
    MOUNT: "model-update-work.mount",
    DROP: "model-recovery.conf",
}
# The installed v9 release predates installation receipts. Recognise only its
# exact checked-in control files; validate its pinned client source separately.
LEGACY = {
    "deploy/model_update.py": "3558469472d10410a7dbcb6711fa628dd74f281481e460dbd41cbf0b70789741",
    "deploy/model_worker.py": "e3414f68d1f504706ea59bb52bc2e098e792aab4cda46e4e12b16a8725f8ca85",
    "sondaml-api-model-recover.service": "ce008e7b084fbc58dce845b182d7065bc3058912b3a8656b1ba3a2807b940656",
    "sondaml-api-model-repair.service": "8c54b79219e684df1b2dc4b58a292e0ef50044f90c19258e942b9ddf1c15c0ce",
    "sondaml-api-model-update.service": "01643d28f6bc675174e2b4197caeb2414d945f27dd238eb0bd3146d451b7f4d5",
    TIMER: "bd0321239f6fe0d4766198d1ef51d4fc28bc9a6745c858926fd045c13c72250d",
    MOUNT: "a7eb5830346b1b1b72b9a5add7b8a91faae9e19c7e477eb2f5020fa39abc22d1",
    DROP: "7285834811cf0968b98c7d7bf8f564b153ec892940f78519d8d2398e00737250",
}


class InstallError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise InstallError(message)


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for buf in iter(lambda: f.read(1024 * 1024), b""):
            h.update(buf)
    return h.hexdigest()


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_file(path, data, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".updater-install-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            os.fchmod(file.fileno(), mode)
            file.flush()
            os.fsync(file.fileno())
        os.replace(tmp, path)
        fsync_dir(path.parent)
    finally:
        Path(tmp).unlink(missing_ok=True)


def save(path, values):
    atomic_file(path, json.dumps(values, sort_keys=True).encode() + b"\n")


def remove(path):
    path.unlink(missing_ok=True)
    fsync_dir(path.parent)


def secure(path):
    st = path.lstat()
    require(
        st.st_uid == os.geteuid()
        and st.st_mode & 0o022 == 0
        and not stat.S_ISLNK(st.st_mode),
        f"Expected administrator-owned protected path: {path}",
    )
    return st.st_mode


def file_hash(path):
    if not path.exists() and not path.is_symlink():
        return None
    require(stat.S_ISREG(secure(path)), f"Unexpected file type: {path}")
    return digest(path)


def readable_mode(path, mode):
    expected = 0o755 if stat.S_ISDIR(mode) else 0o644
    require(stat.S_IMODE(mode) == expected, f"Expected mode {expected:o} for {path}")


def tree_hashes(path, *, snapshot=True):
    root_mode = secure(path)
    require(stat.S_ISDIR(root_mode), f"Expected directory: {path}")
    if snapshot:
        readable_mode(path, root_mode)
    result = {}
    for entry in sorted(path.rglob("*")):
        mode = secure(entry)
        if snapshot:
            readable_mode(entry, mode)
        if not stat.S_ISDIR(mode):
            require(stat.S_ISREG(mode), f"Unexpected snapshot entry: {entry}")
            value = digest(entry)
            if not snapshot:
                value = f"{stat.S_IMODE(mode):o}:{value}"
            result[entry.relative_to(path).as_posix()] = value
    return result


def sync_tree(path):
    # On Linux syncfs commits staged contents and nested dirents on the
    # filesystem before publishing the root dirent. The portable branch also
    # drives disposable filesystem tests on macOS.
    syncfs = getattr(ctypes.CDLL(None, use_errno=True), "syncfs", None)
    if syncfs is not None:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            if syncfs(fd) != 0:
                code = ctypes.get_errno()
                raise OSError(code, os.strerror(code))
        finally:
            os.close(fd)
    else:
        for folder, _, files in os.walk(path, topdown=False):
            for name in files:
                with (Path(folder) / name).open("rb") as f:
                    os.fsync(f.fileno())
            fsync_dir(folder)


def exchange(a, b):
    # Linux renameat2 exchanges two directory entries atomically. Both
    # snapshots stay whole even when the host loses power at this operation.
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rc = libc.renamex_np(
            os.fsencode(a), os.fsencode(b), 2
        )  # RENAME_SWAP for local tests
    else:
        rc = libc.renameat2(-100, os.fsencode(a), -100, os.fsencode(b), 2)
    if rc != 0:
        n = ctypes.get_errno()
        raise OSError(n, os.strerror(n))
    fsync_dir(a.parent)
    fsync_dir(b.parent)


def run(args, **kw):
    return subprocess.run(args, check=True, **kw)


def output(*args):
    return subprocess.check_output(args, text=True).strip()


@contextmanager
def locked(root):
    secure(root)
    with (root / ".model-update.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def assert_idle(root, *, resume_enable=False):
    require(
        not os.path.lexists(root / "model-update-transaction.json"),
        "A release transaction is pending. Recover it with the currently installed updater first.",
    )
    require(
        output("systemctl", "show", TIMER, "-p", "ActiveState", "--value")
        == "inactive",
        "Pause the model-update timer before changing its installation.",
    )
    enabled = subprocess.run(
        ["systemctl", "is-enabled", TIMER], capture_output=True, text=True
    )
    require(
        (
            enabled.returncode in (1, 4)
            and enabled.stdout.strip() in ("disabled", "not-found")
        )
        or (
            resume_enable
            and enabled.returncode == 0
            and enabled.stdout.strip() == "enabled"
        ),
        "Disable the timer before installation.",
    )
    for name in ("update", "repair"):
        require(
            output(
                "systemctl",
                "show",
                f"sondaml-api-model-{name}.service",
                "-p",
                "ActiveState",
                "--value",
            )
            in ("inactive", "failed"),
            "Wait for the running model update or repair.",
        )
    units = output(
        "systemctl",
        "list-units",
        "--state=active,activating,deactivating",
        "--no-legend",
        "--plain",
        "sondaml-model-*.service",
    )
    require(not units, "Wait for an active isolated worker before installing.")


def canonical_active(root, release):
    require(re.fullmatch(r"[a-f0-9]{64}", release), "Invalid release digest")
    path = root / "releases" / release
    require(
        (root / "current").is_symlink()
        and (root / "current").resolve(strict=True) == path,
        "The active release changed.",
    )
    require(
        file_hash(path / "sondaml-engine") == release, "Active binary digest mismatch"
    )
    pid = output("systemctl", "show", "sondaml-api.service", "-p", "MainPID", "--value")
    require(
        pid.isdecimal()
        and pid != "0"
        and Path("/proc", pid, "exe").resolve(strict=True) == path / "sondaml-engine",
        "The selected release must match the running API process.",
    )
    return pid


def account():
    try:
        user = pwd.getpwnam("sondaml-build")
    except KeyError:
        return None
    require(
        user.pw_uid != 0
        and user.pw_dir == "/nonexistent"
        and user.pw_shell == "/usr/sbin/nologin"
        and grp.getgrgid(user.pw_gid).gr_name == "sondaml-build"
        and os.getgrouplist(user.pw_name, user.pw_gid) == [user.pw_gid],
        "Unexpected build account configuration",
    )
    return user.pw_gecos


def inventory(root, units):
    snapshot = root / "updater"
    return {
        "snapshot": (
            fingerprint(tree_hashes(snapshot)) if os.path.lexists(snapshot) else None
        ),
        "units": {name: file_hash(units / name) for name in UNIT_SOURCES},
    }


def stage_sources(src, staging, adapter, policy):
    snap = staging / "updater"
    for record in subprocess.check_output(
        [
            "git",
            "-C",
            src,
            "ls-tree",
            "-rz",
            adapter,
            "--",
            "client",
            "engine",
            "ci",
            "tested-model.json",
        ]
    ).split(b"\0"):
        if not record:
            continue
        meta, rawpath = record.split(b"\t", 1)
        mode, kind, oid = meta.split()
        require(
            kind == b"blob" and mode in (b"100644", b"100755"),
            "Unsupported adapter tree entry",
        )
        filename = snap / os.fsdecode(rawpath)
        filename.parent.mkdir(parents=True, exist_ok=True)
        filename.write_bytes(
            subprocess.check_output(["git", "-C", src, "cat-file", "blob", oid])
        )
    (snap / "deploy").mkdir()
    for name in ("model_install.py", "model_worker.py", "model_update.py"):
        source = src / "deploy" / name
        secure(source)
        shutil.copyfile(source, snap / "deploy" / name)
    atomic_file(
        snap / "adapter.json",
        json.dumps(policy, sort_keys=True).encode() + b"\n",
        0o644,
    )
    unitdir = staging / "units"
    for dest, name in UNIT_SOURCES.items():
        source = src / "deploy" / name
        secure(source)
        atomic_file(unitdir / dest, source.read_bytes(), 0o644)
    # systemd's service umask and an administrator's shell umask may both be 077.
    # Preserve world readability for the unprivileged builder.
    os.chmod(snap, 0o755)
    for entry in snap.rglob("*"):
        os.chmod(entry, 0o755 if entry.is_dir() else 0o644)
    return inventory(staging, unitdir)


def verify_units(staging, units):
    unitdir = staging / "units"
    # Include the existing API fragment when verifying its staged drop-in.
    fragment = Path(
        output(
            "systemctl", "show", "sondaml-api.service", "-p", "FragmentPath", "--value"
        )
    )
    shutil.copyfile(fragment, unitdir / "sondaml-api.service")
    env = dict(os.environ, SYSTEMD_UNIT_PATH=f"{unitdir}:{units}:")
    run(
        [
            "systemd-analyze",
            "verify",
            *[str(unitdir / n) for n in UNIT_SOURCES if n != DROP],
            str(unitdir / "sondaml-api.service"),
        ],
        env=env,
    )


def legacy_matches(root, units, staged):
    snapshot = tree_hashes(root / "updater")
    target = tree_hashes(staged / "updater")
    target.pop("deploy/model_install.py")
    # Earlier writers used different JSON whitespace for the same policy.
    target["adapter.json"] = snapshot.get("adapter.json")
    target.update({k: v for k, v in LEGACY.items() if k.startswith("deploy/")})
    require(
        snapshot == target
        and read(root / "updater/adapter.json")
        == read(staged / "updater/adapter.json"),
        "The existing updater is outside the recognised v9 installation.",
    )
    require(
        all(file_hash(units / n) == LEGACY[n] for n in UNIT_SOURCES),
        "Unknown existing systemd files",
    )
    require(account() == "", "Unknown existing v9 build identity")


def compiler_tree(root):
    tool = root / "toolchains" / TOOL
    return fingerprint(tree_hashes(tool, snapshot=False))


def prepare_toolchain(staging):
    archive = staging / "go.tgz"
    run(
        [
            "curl",
            "-fsSL",
            "--proto",
            "=https",
            "--proto-redir",
            "=https",
            "--max-time",
            "180",
            "--max-filesize",
            str(GO_BYTES),
            f"https://go.dev/dl/{TOOL}.linux-amd64.tar.gz",
            "-o",
            archive,
        ]
    )
    require(
        archive.stat().st_size == GO_BYTES and digest(archive) == GO_SHA,
        "Go download integrity check failed",
    )
    # GNU tar otherwise strips executable/read bits under a restrictive umask.
    run(
        ["tar", "-xzf", archive, "--no-same-owner", "--same-permissions", "-C", staging]
    )
    require(
        output(staging / "go/bin/go", "version") == f"go version {TOOL} linux/amd64",
        "Unexpected Go version",
    )
    return fingerprint(tree_hashes(staging / "go", snapshot=False))


def ensure_tools(root, staging, record):
    marker = record["account"]
    other = account()
    if other is None:
        require(marker != "", "The established v9 build account has disappeared")
        run(
            [
                "useradd",
                "--system",
                "--user-group",
                "--comment",
                marker,
                "--home-dir",
                "/nonexistent",
                "--shell",
                "/usr/sbin/nologin",
                "sondaml-build",
            ]
        )
    else:
        require(other == marker, "Build account ownership mismatch")
    tool = root / "toolchains" / TOOL
    if not os.path.lexists(tool):
        if not tool.parent.exists():
            tool.parent.mkdir()
            os.chmod(tool.parent, 0o755)
        secure(tool.parent)
        sync_tree(staging / "go")
        os.rename(staging / "go", tool)
        fsync_dir(tool.parent)
    require(
        compiler_tree(root) == record["compiler"],
        "Installed Go toolchain differs from the verified distribution",
    )
    link = root / "toolchain"
    if not os.path.lexists(link):
        link.symlink_to(f"toolchains/{TOOL}")
        fsync_dir(root)
    require(
        link.is_symlink() and link.resolve(strict=True) == tool,
        "Unexpected toolchain link",
    )


@contextmanager
def install_workspace(root, *, rehearsal=False):
    # A power loss can interrupt even preflight. Claim one genuinely unique
    # location before mkdir and remember it before consuming any scratch space.
    stem = ".model-rehearsal-" if rehearsal else ".updater-setup-"
    marker = root / (
        "model-rehearsal-work.json" if rehearsal else "model-install-work.json"
    )
    if marker.exists():
        name = read(marker)["directory"]
        require(
            re.fullmatch(re.escape(stem) + "[a-f0-9]{32}", name),
            "Invalid installation scratch name",
        )
        old = root / name
        if os.path.lexists(old):
            require(stat.S_ISDIR(secure(old)), "Invalid recorded installation scratch")
            shutil.rmtree(old)
    require(
        shutil.disk_usage(root).free >= (512 << 20 if rehearsal else 1 << 30),
        "Insufficient free space on the release filesystem for staging",
    )
    name = stem + secrets.token_hex(16)
    stage = root / name
    require(not os.path.lexists(stage), "Installation scratch path already exists")
    save(marker, {"directory": name})
    try:
        stage.mkdir(mode=0o700)
        yield stage
    finally:
        if stage.exists():
            shutil.rmtree(stage)
        remove(marker)


def backup_managed(root, units, staging, record):
    before = record["before"]
    if before["snapshot"] is None:
        return
    previous = root / "model-install-previous"
    if previous.exists():
        secure(previous)
        meta = read(previous / "managed-backup.json")
        require(
            inventory(previous, previous / "units") == meta,
            "Unrecognised updater backup directory",
        )
        if meta == before:
            return
    require(
        inventory(root, units) == before, "Missing backup of pre-installation files"
    )
    backup = staging / "backup"
    backup.mkdir(mode=0o700)
    shutil.copytree(root / "updater", backup / "updater")
    for name in UNIT_SOURCES:
        atomic_file(backup / "units" / name, (units / name).read_bytes(), 0o644)
    save(backup / "managed-backup.json", before)
    for name in ("model-install-state.json", "model-rehearsal-ok.json"):
        if (root / name).is_file():
            shutil.copyfile(root / name, backup / name)
    require(
        inventory(backup, backup / "units") == before,
        "Backup did not match old generation",
    )
    sync_tree(backup)
    if previous.exists():
        exchange(backup, previous)
    else:
        os.rename(backup, previous)
        fsync_dir(root)


def reconcile(
    root, units, staging, record, *, replace=exchange, after=lambda step: None
):
    """Resume changes only while each destination is in its recorded old/new state."""
    before, desired = record["before"], record["desired"]
    current = inventory(root, units)
    for name, old in before["units"].items():
        require(
            current["units"][name] in (old, desired["units"][name]),
            f"Unmanaged change to {name}",
        )
    require(
        current["snapshot"] in (before["snapshot"], desired["snapshot"]),
        "Unmanaged updater snapshot",
    )
    if current["snapshot"] != desired["snapshot"]:
        sync_tree(staging / "updater")
        if current["snapshot"] is None:
            os.rename(staging / "updater", root / "updater")
            fsync_dir(root)
        else:
            replace(staging / "updater", root / "updater")
        after("snapshot")
    for name in UNIT_SOURCES:  # Order deliberately installs the boot dependency last.
        if current["units"][name] != desired["units"][name]:
            atomic_file(units / name, (staging / "units" / name).read_bytes(), 0o644)
            after(name)
    require(
        inventory(root, units) == desired,
        "Installed files disagree with the staged generation",
    )


def provision(root, units, src, adapter, release):
    require(re.fullmatch(r"[a-f0-9]{40}", adapter), "Invalid adapter commit")
    require(
        output("git", "-C", src, "rev-parse", "--verify", adapter + "^{commit}")
        == adapter,
        "Missing adapter commit",
    )
    receipt = root / "model-install-state.json"
    pending = root / "model-install-pending.json"
    with locked(root):
        assert_idle(root)
        pid = canonical_active(root, release)
        if pending.exists():
            plan = read(pending)
            require(
                (plan["adapter"], plan["release"]) == (adapter, release),
                "Resume the original installation inputs",
            )
        else:
            plan = None
        if plan:
            policy = plan["policy"]
        elif (root / "updater").exists():
            policy = read(root / "updater/adapter.json")
            require(
                policy["adapter_revision"] == adapter,
                "Adapter re-pinning needs a separate deployment",
            )
        else:
            policy = {"initial_release": release, "adapter_revision": adapter}
        with install_workspace(root) as staging:
            desired = stage_sources(src, staging, adapter, policy)
            for name in ("api_archive.py", "archive_weather.py"):
                require(
                    digest(staging / "updater/client" / name)
                    == file_hash(root / "current/client" / name),
                    "Archive helper identity mismatch",
                )
            verify_units(staging, units)
            if plan is None and receipt.exists():
                old = read(receipt)
                if old["desired"] == desired and inventory(root, units) == desired:
                    require(
                        compiler_tree(root) == old["compiler"]
                        and account() == old["account"],
                        "Installed toolchain or build identity changed",
                    )
                    print("Requested updater generation is already installed.")
                    return
            compiler = prepare_toolchain(staging)
            if plan is None:
                before = inventory(root, units)
                if receipt.exists():
                    old = read(receipt)
                    require(
                        before == old["desired"],
                        "Installed files no longer match their ownership receipt",
                    )
                    marker = old["account"]
                elif before["snapshot"] is None:
                    require(
                        not any(before["units"].values())
                        and account() is None
                        and not os.path.lexists(root / "toolchain")
                        and not os.path.lexists(root / "toolchains" / TOOL),
                        "First install encountered existing unmanaged resources",
                    )
                    marker = "SondaML hosted model builder"
                else:
                    legacy_matches(root, units, staging)
                    require(compiler_tree(root) == compiler, "Unrecognised v9 compiler")
                    require(
                        (root / "toolchain").is_symlink()
                        and (root / "toolchain").resolve(strict=True)
                        == root / "toolchains" / TOOL,
                        "Unrecognised v9 compiler link",
                    )
                    marker = ""
                plan = dict(
                    compiler=compiler,
                    adapter=adapter,
                    release=release,
                    policy=policy,
                    account=marker,
                    before=before,
                    desired=desired,
                )
                save(pending, plan)
            else:
                require(
                    plan["desired"] == desired and plan["compiler"] == compiler,
                    "Resume with the same reviewed updater source",
                )
            backup_managed(root, units, staging, plan)
            remove(root / "model-rehearsal-ok.json")
            ensure_tools(root, staging, plan)
            reconcile(root, units, staging, plan)
            run(["systemctl", "daemon-reload"])
            # No transaction under our lock: stable boot wrapper exits success before taking the coordinator lock.
            run(["systemctl", "start", "sondaml-api-model-recover.service"])
            require(
                canonical_active(root, release) == pid,
                "API process changed during provisioning",
            )
            save(receipt, plan)
            remove(pending)
    print(
        "Updater installed. Run install-model-updater.sh rehearse, then install-model-updater.sh enable."
    )


def generation(root, units, *, verify_compiler=False):
    require(
        not (root / "model-install-pending.json").exists(),
        "Resume the incomplete installation first",
    )
    state = read(root / "model-install-state.json")
    require(
        inventory(root, units) == state["desired"],
        "Installed updater or systemd definitions changed",
    )
    require(account() == state["account"], "Installed build account identity changed")
    tool = root / "toolchains" / TOOL
    require((root / "toolchain").resolve(strict=True) == tool, "Invalid toolchain")
    go_hash = file_hash(tool / "bin/go")
    require(go_hash is not None, "Missing Go compiler")
    if verify_compiler:
        require(
            compiler_tree(root) == state["compiler"],
            "Compiler tree changed since provisioning",
        )
    return fingerprint(
        {"installation": state["desired"], "compiler": state["compiler"], "go": go_hash}
    )


def ensure_ready(root, units, *, verify_compiler=False):
    receipt = read(root / "model-rehearsal-ok.json")
    require(
        isinstance(receipt, dict)
        and all(
            isinstance(receipt.get(key), str)
            and re.fullmatch(r"[a-f0-9]{%d}" % width, receipt[key])
            for key, width in (
                ("generation", 64),
                ("sealed_sha256", 64),
                ("release", 64),
                ("revision", 40),
            )
        ),
        "Incomplete or invalid sealed rehearsal receipt",
    )
    require(
        receipt.get("generation")
        == generation(root, units, verify_compiler=verify_compiler),
        "Rehearse the current installed generation",
    )


def rehearse(root, units):
    with locked(root):
        assert_idle(root)
        remove(root / "model-rehearsal-ok.json")
        gen = generation(root, units, verify_compiler=True)
        sys.path.insert(0, str(root / "updater/deploy"))
        import model_update

        ops = model_update.System()
        controller = model_update.Controller(root, ops)
        active = controller.active()
        revision = controller.release(active)
        ops.verify_local(revision)
        run(["systemctl", "start", MOUNT])
        require(
            not ops.cleanup_work(),
            "Wait for the previous model worker before rehearsal",
        )
        with install_workspace(root, rehearsal=True) as stage:
            candidate = stage / "sondaml-engine"
            tested = ops.rehearse(revision, candidate)
            binary = digest(candidate)
            require(tested == binary, "Sealed digest changed after rehearsal")
        ops.verify_local(revision)
        require(
            gen == generation(root, units, verify_compiler=True)
            and controller.active() == active,
            "Installed generation changed during rehearsal",
        )
        save(
            root / "model-rehearsal-ok.json",
            dict(
                generation=gen, release=active, revision=revision, sealed_sha256=binary
            ),
        )
    print(f"Rehearsed {revision} with sealed binary {binary}")


def enable(root, units):
    with locked(root):
        # If interrupted between enable and start, the timer is enabled but
        # remains inactive. Repeat the checks, then resume startup.
        assert_idle(root, resume_enable=True)
        ensure_ready(root, units, verify_compiler=True)
        receipt = read(root / "model-rehearsal-ok.json")
        canonical_active(root, receipt["release"])
        # Enabling under the lock prevents another installer entering. Start
        # after unlock so a persistent catch-up tick can immediately acquire it.
        run(["systemctl", "enable", TIMER])
    run(["systemctl", "start", TIMER])


def main(args):
    require(
        os.geteuid() == 0
        and platform.system() == "Linux"
        and platform.machine() == "x86_64",
        "Expected Linux/amd64 administrator",
    )
    if args in (["guard"], ["rehearse"], ["enable"]):
        {"guard": ensure_ready, "rehearse": rehearse, "enable": enable}[args[0]](
            ROOT, UNITS
        )
    else:
        require(
            len(args) == 2,
            "Usage: install-model-updater.sh ADAPTER_SHA ACTIVE_DIGEST | rehearse | enable",
        )
        secure(SRC)
        provision(ROOT, UNITS, SRC, *args)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (
        OSError,
        ValueError,
        KeyError,
        subprocess.SubprocessError,
        InstallError,
    ) as exc:
        print(f"Updater provisioning failed: {exc}", file=sys.stderr)
        sys.exit(1)
