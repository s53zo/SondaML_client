"""Verify the released engine and the public record formatter against one another."""
import json
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "client"))
from output_format import output_record


def check_engine(program, revision):
    at = "2020-03-01T04:15:00Z"
    request = dict(tx_lat=47, tx_lon=16, rx_lat=41, rx_lon=-75, hours=1, at=at)
    run = subprocess.run([program], input=json.dumps(request) + "\n", text=True,
                         capture_output=True, check=True, timeout=15)
    records = json.loads(run.stdout)["records"]
    if len(records) != 9:
        raise ValueError(f"Expected nine bands, received {len(records)}")
    features = {"SFINow", "SFI72hMean", "Hp30Lag1", "Hp3012hMax", "Hp3024hMean",
                "BzSouth3h", "Vsw3h", "DstNow", "Dst24hMin"}
    streams = {"SFI", "Hp30", "Dst", "Vsw", "Bz"}
    for record in records:
        row = output_record(record)
        weather = row["weather"]
        snapshot = weather["snapshot"]
        if (row["upstream_revision"] != revision or row["time_utc"] != at or
                type(row["weight_lp_pct"]) is not int or weather["mode"] != "historical" or
                weather["status"] != "quiet_defaults" or set(weather["fallback_inputs"]) != streams or
                snapshot["EvaluatedAtUTC"] != at or not features <= snapshot["Features"].keys()):
            raise ValueError("Incompatible prediction or weather record")
        for key in ["snr_sp_db", "sigma_sp_db", "snr_lp_db", "sigma_lp_db", "snr_total_db", "sigma_total_db"]:
            if type(row[key]) is not int:
                raise ValueError(f"Invalid numeric field {key}")
        for key in streams:
            diag = snapshot[key]
            if diag["HasValid"] is not False or not {"LastValidUTC", "GapHours", "Source"} <= diag.keys():
                raise ValueError(f"Incompatible {key} weather provenance")


if __name__ == "__main__":
    check_engine(*sys.argv[1:])
