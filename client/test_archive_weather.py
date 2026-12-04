import json
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

import archive_weather as a


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.at = a._stamp("2020-06-02T03:13:00Z")
        self.start = self.at.replace(hour=0, minute=0)
        self.end = self.start + a.DAY

    def test_gfz_utc_and_no_sentinels(self):
        payload = {"Hp30": [0.0, None, 99.0, 3.2, 4.0, 5.0],
                   "datetime": ["2020-06-02T00:00:00Z", "2020-06-02T00:30:00Z",
                                "2020-06-02T01:00:00Z", "2020-06-02T01:30:00Z",
                                "2020-06-02T02:00:01Z", "2020-06-03T00:00:00Z"]}
        with patch.object(a, "_download", return_value=json.dumps(payload)):
            rows = list(a._gfz("hp", self.start, self.end))
        self.assertEqual([(r[1], r[2]) for r in rows],
                         [("2020-06-02T00:00:00Z", 0), ("2020-06-02T01:30:00Z", 3.2)])

    def test_hourly_mean_keeps_signed_bz_and_counts_distinct_minutes(self):
        csv = """# NOAA magnetic series
time_utc,value
2020-06-02T00:00:00Z,-8
2020-06-02T00:01:00Z,2
2020-06-02T00:01:00Z,2
2020-06-02T00:02:00Z,999.9
2020-06-03T00:00:00Z,1
"""
        with patch.object(a, "_download", return_value=csv):
            rows = list(a._rtsw("bz", self.start, self.end))
        self.assertEqual(rows, [("bz", "2020-06-02T00:00:00Z", -3,
                                 "NOAA SWPC RTSW via Observatoire", 2)])

    def test_kyoto_base_fill_and_month_boundary(self):
        # The WDC base is in hundreds of nT; each of 24 hourly fields is I4.
        line = "DST2006*02  X220" + f"{-1:4}" + "".join(f"{n:4}" for n in [12, 9999] + [4]*22)
        with patch.object(a, "_download", return_value=line):
            rows = list(a._kyoto_month(self.start, self.end))
        self.assertEqual(len(rows), 23)
        self.assertEqual(rows[0][1:3], ("2020-06-02T00:00:00Z", -88))
        sa = a._stamp("2020-05-31T00:00:00Z")
        tasks = list(a._jobs({"dst": (sa, self.end)}))
        self.assertEqual([x[0] for x in tasks], ["dst-202005", "dst-202006"])
        self.assertEqual(tasks[0][2][1], tasks[1][2][0])

    def test_omni_hour_columns_and_fill(self):
        values = ["2020", "154", "0"] + ["0"]*22
        values[15], values[16], values[24] = "91", "-7.9", "480"
        line0 = " ".join(values)
        values[2], values[16], values[24] = "1", "999.9", "9999."
        with patch.object(a, "_download", return_value=line0 + "\n" + " ".join(values)):
            rows = list(a._omni_year(self.start, self.end))
        self.assertEqual([(r[0], r[2]) for r in rows], [("bz", -7.9), ("speed", 480)])

    def test_freezes_missing_days_and_returns_only_completed_bins(self):
        service = a.ArchiveWeather()
        self.addCleanup(service.close)
        samples = [
            {"kind": "bz", "bin": "2020-06-02T02:00:00Z", "value": -5, "source": "fixture",
             "minutes": 2},
            {"kind": "bz", "bin": "2020-06-02T03:00:00Z", "value": 7, "source": "fixture"},
            {"kind": "hp", "bin": "2020-06-02T03:00:00Z", "value": 3, "source": "fixture"},
            {"kind": "sfi", "bin": "2020-06-02T00:00:00Z", "value": 100, "source": "fixture"}]
        with patch.object(service, "_acquire", return_value=samples) as acquire:
            self.assertEqual(service.fetch(self.at, 1)["observations"], samples[:1])
            second = service.fetch(self.at, 2)["observations"]
            self.assertEqual(len(second), 3)
            self.assertEqual({r["kind"] for r in second}, {"bz", "hp"})
            self.assertEqual(service.fetch(self.at, 1)["observations"], samples[:1])
            acquire.assert_called_once()
            self.assertEqual(set(acquire.call_args.args[0]), set(a.STEP))

    def test_deadline_keeps_finished_sources_and_reaps_worker(self):
        service = a.ArchiveWeather()
        self.addCleanup(service.close)
        popen = subprocess.Popen
        children = []

        def spawn(command, **kwargs):
            script = ("import json,pathlib,sys,time; json.load(sys.stdin); "
                      "pathlib.Path(sys.argv[1],'hp.json').write_text("
                      "'[[\"hp\",\"2020-06-02T02:00:00Z\",3.0,\"fixture\"]]'); time.sleep(20)")
            child = popen([sys.executable, "-c", script, command[-1]], **kwargs)
            children.append(child)
            return child

        with patch.object(a.subprocess, "Popen", side_effect=spawn), patch.object(a, "WORKER_TIMEOUT", .6):
            start = time.monotonic()
            result = service.fetch(self.at, 1)
        self.assertLess(time.monotonic() - start, 4)
        self.assertIsNotNone(children[0].poll())
        self.assertEqual([r["kind"] for r in result["observations"]], ["hp"])
        self.assertEqual(result["observations"][0]["source"], "fixture")
        service.close()
        self.assertFalse(Path(service._dir).exists())


if __name__ == "__main__":
    unittest.main()
