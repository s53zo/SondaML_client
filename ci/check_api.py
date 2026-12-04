"""Smoke-test the built HTTP executable with a loopback SH6 and offline archive."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.request import Request, urlopen


@contextmanager
def local_lookup():
    requests = []

    class Lookup(BaseHTTPRequestHandler):
        def do_POST(self):
            calls = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["calls"]
            requests.append((self.path, calls))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"rows": [[c, "FN21RE"] for c in calls],
                                         "missing": []}).encode())

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Lookup) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/sh6/lookup", requests
        finally:
            server.shutdown()
            thread.join()


def check_api(program, revision):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    addr = f"127.0.0.1:{port}"
    with tempfile.TemporaryDirectory() as tmp, local_lookup() as (lookup, requests):
        script = Path(tmp) / "offline.py"
        script.write_text(
            'import json\nprint(json.dumps({"sources": dict.fromkeys('
            '["hp", "sfi", "dst", "speed", "bz"], "offline fixture"), "observations": []}))\n',
            encoding="utf-8")
        env = dict(os.environ, SONDAML_LISTEN=addr, SONDAML_SH6_URL=lookup,
                   SONDAML_PYTHON=sys.executable, SONDAML_ARCHIVE_SCRIPT=str(script))
        process = subprocess.Popen([program, "--api"], env=env)
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and process.poll() is None:
                try:
                    with urlopen(f"http://{addr}/health", timeout=1) as health:
                        if json.load(health)["upstream_revision"] == revision:
                            break
                except OSError:
                    time.sleep(.05)
            else:
                raise RuntimeError("API did not start with the expected revision")
            pair = dict(tx="A1", rx="B2", tx_grid="JN86CQ", at="29/11/2020 03:13",
                        frequency_khz=7055, mode="CW")
            body = json.dumps({"pairs": [dict(pair, id="a"), dict(pair, id="b"),
                                         dict(pair, id="bad", hours=0)]}).encode()
            request = Request(f"http://{addr}/sondaml/v1/predict", data=body,
                              headers={"Content-Type": "application/json"})
            with urlopen(request, timeout=10) as response:
                result = json.load(response)
            a, b, bad = result["results"]
            if ([r["id"] for r in (a, b, bad)] != ["a", "b", "bad"] or not bad.get("error")
                    or requests != [("/sh6/lookup", ["B2"])]):
                raise ValueError("Invalid ordered result or redundant/local lookup error")
            if a["tx"]["source"] != "override" or b["rx"]["source"] != "sh6":
                raise ValueError("Invalid endpoint provenance")
            p, = a["predictions"]
            weather = result["weather"][p["weather_id"]]
            score = p["mode_assessment"]
            probability = .5 * math.erfc((score["threshold_db"] - score["adjusted_snr_db"])
                                         / (math.sqrt(2) * p["sigma_total_db"]))
            if (p["time_utc"] != "2020-11-29T03:13:00Z" or p["frequency_khz"] != 7055
                    or p != b["predictions"][0] or len(result["weather"]) != 1
                    or score["adjusted_snr_db"] != p["snr_total_db"] + score["offset_db"]
                    or not math.isclose(score["probability"], probability)
                    or weather["status"] != "quiet_defaults" or len(weather["fallback_inputs"]) != 5):
                raise ValueError("Invalid model, calibration or weather output")
        finally:
            process.terminate()
            try:
                process.wait(timeout=12)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
