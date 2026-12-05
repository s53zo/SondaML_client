"""Unprivileged, bounded preparation and offline verification of a model release."""

from pathlib import Path
import os
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "client"))
sys.path.insert(0, str(ROOT / "ci"))
import updater
from check_api import check_api


def checked_sha(value):
    return updater.revision({"upstream_revision": value})


def work_environment(path, *, prepare):
    # The systemd coordinator supplies an empty directory on the capped build
    # filesystem. Keep implicit compiler, module, HTTP and temporary caches there.
    work = Path(path)
    if not work.is_absolute() or work.is_symlink() or not work.is_dir():
        raise updater.UpdateError("Expected an absolute workspace directory")
    if work.stat().st_uid != os.geteuid():
        raise updater.UpdateError("The build user must own the workspace")
    if prepare:
        if any(work.iterdir()):
            raise updater.UpdateError("Source preparation requires an empty workspace")
        for subdir in ("home", "tmp", "gocache", "gopath"):
            (work / subdir).mkdir(mode=0o700)
    # No caller Git filters, credential helpers, hooks, Go environment or proxies.
    trusted_path = os.environ.get("PATH", os.defpath)
    os.environ.clear()
    os.environ.update({
        "PATH": trusted_path, "LANG": "C", "HOME": str(work / "home"),
        "TMPDIR": str(work / "tmp"), "GOCACHE": str(work / "gocache"),
        "GOPATH": str(work / "gopath"), "GOENV": "off", "GOTOOLCHAIN": "local",
        "GOWORK": "off", "GOPROXY": "off", "GOSUMDB": "off", "GOFLAGS": "",
        "GOMAXPROCS": "2", "CGO_ENABLED": "0", "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ALLOW_PROTOCOL": "https",
        "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "PYTHONDONTWRITEBYTECODE": "1",
    })
    os.chdir(work)
    tempfile.tempdir = str(work / "tmp")
    return work


def require_descendant(upstream, active, target):
    """Use the verified commit graph; never infer ordering from timestamps."""
    checked_sha(active)
    checked_sha(target)
    if active == target:
        raise updater.UpdateError("A model update must advance the active commit")
    # fetch_source deliberately starts with a shallow checkout. Obtain all
    # ancestral commits without downloading historic trees or blobs. This
    # remains correct over long update gaps and merge commits.
    if updater.git(["rev-parse", "--is-shallow-repository"], upstream) == "true":
        updater.git(["fetch", "--unshallow", "--no-tags", "--filter=tree:0",
                     "origin", target], upstream)
    try:
        updater.git(["merge-base", "--is-ancestor", active, target], upstream)
    except updater.UpdateError as exc:
        raise updater.UpdateError("Tested revision is not a verified descendant of the active model") from exc


def prepare_source(work, active, target, *, rehearsal=False):
    checked_sha(active)
    checked_sha(target)
    if rehearsal != (active == target):
        raise updater.UpdateError("Same-revision preparation is restricted to isolated rehearsal")
    upstream = work / "upstream"
    updater.fetch_source(target, upstream)
    if not rehearsal:
        require_descendant(upstream, active, target)
    updater.git(["update-ref", "refs/heads/candidate", target], upstream)


def verify_candidate(work, target):
    checked_sha(target)
    upstream = work / "upstream"
    if updater.git(["rev-parse", "--verify", "refs/heads/candidate"], upstream) != target:
        raise updater.UpdateError("Prepared upstream does not match the requested candidate")
    # Check the staged source selected by the online phase against its actual
    # Git objects. This phase runs in a separate loopback-only network namespace.
    updater.git(["diff", "--quiet", "--cached", target, "--", *updater.SOURCE_PATHS], upstream)
    updater.git(["diff", "--quiet", "--", *updater.SOURCE_PATHS], upstream)
    if updater.git(["ls-files", "--others", "--", *updater.SOURCE_PATHS], upstream):
        raise updater.UpdateError("Prepared upstream contains extra source files")
    binary = updater.build_engine(target, upstream, work)
    # Real daemon and REST predictions on a separate ephemeral loopback port;
    # all callsigns/weather used by the smoke fixture are deterministic.
    check_api(str(binary), target)


def main(argv):
    if os.geteuid() == 0:
        raise updater.UpdateError("Run every worker phase as the dedicated unprivileged user")
    if argv == ["manifest"]:
        # remote_revision uses a child process with a hard wall-clock deadline
        # and a 4096-byte maximum for the fixed, public HTTPS manifest.
        print(updater.remote_revision(timeout=12))
    elif len(argv) == 4 and argv[0] == "prepare":
        active, target, path = argv[1:]
        prepare_source(work_environment(path, prepare=True), active, target)
    elif len(argv) == 3 and argv[0] == "prepare-rehearsal":
        active, path = argv[1:]
        prepare_source(work_environment(path, prepare=True), active, active, rehearsal=True)
    elif len(argv) == 3 and argv[0] == "verify":
        target, path = argv[1:]
        verify_candidate(work_environment(path, prepare=False), target)
    else:
        raise updater.UpdateError("Expected manifest, prepare ACTIVE TARGET WORK, "
                                  "prepare-rehearsal ACTIVE WORK, or verify TARGET WORK")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (updater.UpdateError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Model worker failed: {exc}", file=sys.stderr)
        sys.exit(1)
