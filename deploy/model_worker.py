"""Unprivileged, bounded preparation and offline verification of a model release."""

from pathlib import Path
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "client"))
sys.path.insert(0, str(ROOT / "ci"))
import updater
from check_api import check_api
from check_protocol import check_engine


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


def check_sources(upstream, target):
    checked_sha(target)
    if updater.git(["rev-parse", "--verify", "refs/heads/candidate"], upstream) != target:
        raise updater.UpdateError("Prepared upstream does not match the requested candidate")
    updater.git(["diff", "--quiet", "--cached", target, "--", *updater.SOURCE_PATHS], upstream)
    updater.git(["diff", "--quiet", "--", *updater.SOURCE_PATHS], upstream)
    if updater.git(["ls-files", "--others", "--", *updater.SOURCE_PATHS], upstream):
        raise updater.UpdateError("Prepared upstream contains extra source files")


def test_sources(work, prepared, target):
    upstream = prepared / "upstream"
    check_sources(upstream, target)
    # This copy and its complete Go cache disappear before final compilation.
    adapter = work / "adapter"
    shutil.copytree(prepared / "adapter", adapter)
    suites = [
        (upstream, ["-run", "^TestGoldenParity1000Vectors$", "./internal/propprior"], "TestGoldenParity1000Vectors"),
        (adapter, ["./..."], "TestAdapterGoldenReference"),
    ]
    os.environ["SONDAML_UPSTREAM_DIR"] = str(upstream)
    for cwd, packages, required in suites:
        events = updater.run(["go", "test", "-json", "-count=1", *packages], cwd)
        if not any(row.get("Action") == "pass" and row.get("Test") == required
                   for row in map(json.loads, events.splitlines())):
            raise updater.UpdateError(f"Required reference test {required} did not run")


def compile_final(work, prepared, target):
    check_sources(prepared / "upstream", target)
    # No upstream tests or candidate executables run in this phase. The Go
    # compiler sees the prepared adapter and upstream through read-only mounts.
    updater.run(["go", "build", "-mod=readonly", "-trimpath", "-ldflags",
                 "-X main.upstreamRevision=" + target,
                 "-o", str(work / "sondaml-engine"), "."], prepared / "adapter")


# Independent reference entry point: use the upstream Go API directly at the
# same two coordinates/times as the public adapter. Both arcs and the short-
# path-only case are covered; it emits full-precision values on every band.
REFERENCE = """package main
import (
    "encoding/json"
    "os"
    "time"
    "dxcluster/internal/propprior"
)
func main() {
    var in struct { TXLat, TXLon, RXLat, RXLon float64; Time time.Time }
    if err := json.NewDecoder(os.Stdin).Decode(&in); err != nil { panic(err) }
    model, err := propprior.LoadEmbedded()
    if err != nil { panic(err) }
    features := propprior.NewSpaceWeatherStore().Evaluate(in.Time).Features
    for _, f := range []float64{3.75,5.37,7.15,10.13,14.18,18.12,21.23,24.94,28.85} {
        p, err := model.Predict(propprior.PathRequest{TXLat:in.TXLat,TXLon:in.TXLon,
            RXLat:in.RXLat,RXLon:in.RXLon, Time:in.Time, FreqMHz:f,SpaceWeatherFeatures:features})
        if err != nil { panic(err) }
        if err=json.NewEncoder(os.Stdout).Encode(map[string]any{
            "freq_mhz":f,"lp_evaluated":p.LPEvaluated,"snr_sp_db":p.SnrSP,"sigma_sp_db":p.SigmaSP,
            "snr_lp_db":p.SnrLP,"sigma_lp_db":p.SigmaLP,"snr_total_db":p.SnrTotal,
            "sigma_total_db":p.SigmaTotal,"weight_lp":p.WeightLP}); err != nil { panic(err) }
    }
}
"""


def data_run(binary, request):
    reply = subprocess.run([str(binary)], input=json.dumps(request)+"\n", text=True,
                           capture_output=True, check=True, timeout=15)
    return [json.loads(line) for line in reply.stdout.splitlines()]


def file_sha(binary):
    h = hashlib.sha256()
    with binary.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_sealed(work, prepared, binary, target, sha256):
    if file_sha(binary) != sha256:
        raise updater.UpdateError("Sealed engine digest mismatch before verification")
    check_sources(prepared / "upstream", target)
    # This verifier has its own initially empty work/cache. It derives both
    # expected rows before the sealed executable is invoked for the first time.
    shutil.copyfile(prepared / "adapter/go.mod", work / "go.mod")
    (work / "reference.go").write_text(REFERENCE, encoding="utf-8")
    oracle = work / "reference"
    updater.run(["go", "build", "-mod=readonly", "-o", str(oracle), "."], work)
    at = "2024-03-14T11:37:00Z"
    checks = []
    for lat, lon, lp in [(47.3, 16.4, False), (41.1, -74.5, True)]:
        reference = data_run(oracle, dict(TXLat=47., TXLon=16., RXLat=lat, RXLon=lon, Time=at))
        if len(reference) != 9 or any(r["lp_evaluated"] != lp for r in reference):
            raise updater.UpdateError("Incomplete short/long-path numeric reference")
        checks.append((dict(tx_lat=47., tx_lon=16., rx_lat=lat, rx_lon=lon, hours=1, at=at), reference))
    if updater.run([str(binary), "--revision"], work, timeout=10).strip() != target:
        raise updater.UpdateError("Sealed engine revision mismatch")
    for request, reference in checks:
        reply, = data_run(binary, request)
        records = reply["records"]
        if len(records) != len(reference):
            raise updater.UpdateError("Sealed engine band count mismatch")
        for record, expected in zip(records, reference):
            if record["upstream_revision"] != target or record["lp_evaluated"] is not expected["lp_evaluated"]:
                raise updater.UpdateError("Sealed engine identity or path flag mismatch")
            for key, value in expected.items():
                if key != "lp_evaluated" and not math.isclose(record[key], value, rel_tol=0, abs_tol=1e-6):
                    raise updater.UpdateError(f"Sealed engine numeric reference mismatch for {key}")
    check_engine(str(binary), target)
    check_api(str(binary), target)
    if file_sha(binary) != sha256:
        raise updater.UpdateError("Sealed engine digest mismatch after verification")


def main(argv):
    if os.geteuid() == 0:
        raise updater.UpdateError("Run every worker phase as the dedicated unprivileged user")
    if argv == ["manifest"]:
        print(updater.remote_revision(timeout=12))
    elif len(argv) == 4 and argv[0] in ("prepare", "prepare-rehearsal"):
        phase, active, target, path = argv
        prepared = work_environment(path, prepare=True)
        prepare_source(prepared, active, target, rehearsal=phase == "prepare-rehearsal")
        updater.prepare_adapter(prepared / "upstream", prepared / "adapter")
    elif len(argv) in (4, 5) and argv[0] in ("test", "compile", "sealed"):
        phase, target, work_dir, prepared_dir, *extra = argv
        work = work_environment(work_dir, prepare=True)
        prepared = Path(prepared_dir)
        if phase == "sealed" and len(extra) == 1:
            verify_sealed(work, prepared, work.parent / "sealed-engine", target, extra[0])
        elif phase == "compile" and not extra:
            compile_final(work, prepared, target)
        elif phase == "test" and not extra:
            test_sources(work, prepared, target)
        else:
            raise updater.UpdateError("Invalid worker phase arguments")
    else:
        raise updater.UpdateError("Invalid model worker arguments")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (updater.UpdateError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Model worker failed: {exc}", file=sys.stderr)
        sys.exit(1)
