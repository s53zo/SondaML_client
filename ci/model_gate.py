"""Resolve a candidate, test it offline, or promote a previously tested revision."""

import json
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "client"))
sys.path.insert(0, str(ROOT / "deploy"))
import updater
from check_api import check_api
from model_worker import require_descendant


def may_promote(event, ref):
    return event in ("schedule", "workflow_dispatch") and ref == "refs/heads/main"


def pinned_revision(root):
    # A PR may change its manifest. Only the small JSON file is data for the
    # trusted online selection step; never follow links into the runner.
    path = root / "tested-model.json"
    if path.is_symlink() or not path.is_file():
        raise updater.UpdateError("Expected a regular tested-model.json")
    with path.open("rb") as source:
        data = source.read(4097)
    if len(data) > 4096:
        raise updater.UpdateError("Model manifest exceeds 4096 bytes")
    return updater.revision(json.loads(data))


def model_changed(upstream, pinned, candidate):
    if candidate == pinned:
        return False
    # The same rule is enforced by the production updater. Obtain the full
    # commit graph while keeping working-tree blobs sparse.
    require_descendant(upstream, pinned, candidate)
    before = updater.git(["ls-tree", "-r", pinned, "--", *updater.SOURCE_PATHS], upstream)
    after = updater.git(["ls-tree", "-r", candidate, "--", *updater.SOURCE_PATHS], upstream)
    return before != after


def prepare(directory, tested_client, event, ref):
    baseline = pinned_revision(ROOT)
    candidate = pinned_revision(tested_client)
    watch = may_promote(event, ref)
    if watch:
        refs = updater.git(["ls-remote", "--exit-code", updater.UPSTREAM, "refs/heads/main"], ROOT)
        candidate = updater.revision({"upstream_revision": refs.split()[0]})
    updater.fetch_source(candidate, directory)
    changed = model_changed(directory, baseline, candidate)
    # PR and push verification test the proposed client, even when the pinned
    # upstream SHA is unchanged. Scheduled polls skip an unchanged model.
    return candidate, watch and changed, event != "schedule" or changed


def promote(candidate, event, ref):
    if not may_promote(event, ref):
        raise updater.UpdateError("Promotion requires a scheduled or manual run on main")
    pinned = pinned_revision(ROOT)
    candidate = updater.revision({"upstream_revision": candidate})
    with tempfile.TemporaryDirectory() as work:
        upstream = Path(work) / "upstream"
        updater.fetch_source(candidate, upstream)
        if not model_changed(upstream, pinned, candidate):
            raise updater.UpdateError("No verified downstream model change to promote")
    (ROOT / "tested-model.json").write_text(json.dumps({"upstream_revision": candidate}, indent=2) + "\n")


def main(action):
    if action == "prepare":
        event, ref = os.environ["GITHUB_EVENT_NAME"], os.environ["GITHUB_REF"]
        tested_client = Path(os.environ["CLIENT_ROOT"])
        sha, publish, test = prepare(Path(os.environ["RUNNER_TEMP"]) / "upstream", tested_client, event, ref)
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print("revision=" + sha, file=output)
            print("promote=" + str(publish).lower(), file=output)
            print("test=" + str(test).lower(), file=output)
    elif action == "verify":
        sha = updater.revision({"upstream_revision": os.environ["CANDIDATE"]})
        with tempfile.TemporaryDirectory() as work:
            engine = updater.build_engine(sha, Path("/upstream"), Path(work))
            check_api(str(engine), sha)
    elif action == "promote":
        promote(os.environ["CANDIDATE"], os.environ["GITHUB_EVENT_NAME"], os.environ["GITHUB_REF"])
    else:
        raise SystemExit("usage: model_gate.py prepare|verify|promote")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) == 2 else "")
