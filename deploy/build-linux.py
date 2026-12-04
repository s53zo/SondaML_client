"""Build a privately deployed Linux/amd64 server from the tested upstream source."""
import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "client"))
import updater


def build(output):
    output = output.resolve()
    if output.exists():
        raise SystemExit("Choose a new output directory.")
    sha = updater.revision(json.loads((ROOT / "tested-model.json").read_text()))
    with tempfile.TemporaryDirectory() as name:
        work = Path(name)
        upstream = work / "upstream"
        updater.fetch_source(sha, upstream)
        updater.build_engine(sha, upstream, work)
        binary = work / "linux-sondaml-engine"
        env = dict(os.environ, GOWORK="off", GOFLAGS="", GOTOOLCHAIN="local",
                   CGO_ENABLED="0", GOOS="linux", GOARCH="amd64", GOPROXY="off")
        updater.run(["go", "build", "-trimpath", "-ldflags", "-X main.upstreamRevision=" + sha,
                     "-o", str(binary), "."], work / "adapter", env)
        output.mkdir()
        (output / "client").mkdir()
        shutil.copy2(binary, output / "sondaml-engine")
        for script in ("archive_weather.py", "api_archive.py"):
            shutil.copyfile(ROOT / "client" / script, output / "client" / script)
        shutil.copyfile(ROOT / "tested-model.json", output / "tested-model.json")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    build(parser.parse_args().output)
