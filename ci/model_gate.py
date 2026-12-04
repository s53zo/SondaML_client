"""Resolve a candidate, test it offline, or promote a previously tested revision."""

import json
import os
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "client"))
import updater
from check_api import check_api


def prepare():
    directory = Path(os.environ["RUNNER_TEMP"]) / "upstream"
    pinned = updater.revision(updater.read_state(updater.ROOT / "tested-model.json"))
    sha = pinned
    watch = os.environ.get("GITHUB_EVENT_NAME") in ("schedule", "workflow_dispatch")
    if watch:
        refs = updater.git(["ls-remote", "--exit-code", updater.UPSTREAM, "refs/heads/main"], updater.ROOT)
        sha = updater.revision({"upstream_revision": refs.split()[0]})
    updater.fetch_source(sha, directory)
    changed = False
    if sha != pinned:
        updater.git(["fetch", "--no-tags", "--depth=1", "--filter=blob:none", "origin", pinned], directory)
        before = updater.git(["ls-tree", "-r", pinned, "--", *updater.SOURCE_PATHS], directory)
        after = updater.git(["ls-tree", "-r", sha, "--", *updater.SOURCE_PATHS], directory)
        changed = before != after
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print("revision=" + sha, file=output)
        print("promote=" + str(changed).lower(), file=output)
        print("test=" + str(changed or not watch or os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch").lower(),
              file=output)


if sys.argv[1:] == ["prepare"]:
    prepare()
elif sys.argv[1:] == ["verify"]:
    sha = updater.revision({"upstream_revision": os.environ["CANDIDATE"]})
    with tempfile.TemporaryDirectory() as work:
        engine = updater.build_engine(sha, Path("/upstream"), Path(work))
        check_api(str(engine), sha)
elif sys.argv[1:] == ["promote"]:
    sha = updater.revision({"upstream_revision": os.environ["CANDIDATE"]})
    (updater.ROOT / "tested-model.json").write_text(json.dumps({"upstream_revision": sha}, indent=2) + "\n")
else:
    raise SystemExit("usage: model_gate.py prepare|verify|promote")
