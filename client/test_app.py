import contextlib
from datetime import datetime, timezone, timedelta
import io
import json
from pathlib import Path
import subprocess
import tempfile
import sys
import unittest
from unittest.mock import Mock, patch

import app


class ClientTests(unittest.TestCase):
    def test_lookup_contract_and_centres(self):
        def reply(request, timeout):
            self.assertEqual(request.full_url, app.SH6_URL)
            self.assertEqual(request.get_method(), "POST")
            self.assertEqual(json.loads(request.data), {"calls": ["S53ZO", "N2WQ", "Z9XX"]})
            self.assertGreater(timeout, 0)
            return io.BytesIO(b'{"rows":[["S53ZO","JN86CQ"],["N2WQ","FN21"]],"missing":["Z9XX"]}')

        with patch.object(app, "urlopen", side_effect=reply):
            locations = app.lookup(["S53ZO", "N2WQ", "S53ZO", "Z9XX"])
        endpoint = app.endpoint("S53ZO", locations["S53ZO"])
        self.assertAlmostEqual(endpoint["lat"], 46.6875)
        self.assertAlmostEqual(endpoint["lon"], 16.20833333333)
        self.assertEqual(app.endpoint("N2WQ", locations["N2WQ"]),
                         dict(callsign="N2WQ", grid="FN21", lat=41.5, lon=-75))
        self.assertIsNone(locations["Z9XX"])

    def test_lookup_error_bounds_and_recovery(self):
        for body in (b"{}", b"not-json", b"a" * (app.LOOKUP_LIMIT + 1)):
            with self.subTest(length=len(body)), patch.object(app, "urlopen", return_value=io.BytesIO(body)):
                with self.assertRaises(app.PredictionError):
                    app.lookup(["N2WQ"])

    def test_batch_keeps_duplicates_and_recovers_from_missing_and_bad_input(self):
        service = app.Predictor(batch=True)
        self.addCleanup(service.close)
        records = [{"hour": hour, "band": band, "weight_lp": 0.37} for hour in range(24) for band in range(9)]
        data = "\n".join(("N2WQ S53ZO", "bad-line", "ZZ1XX S53ZO", "x" * 8000, "S53ZO N2WQ", "N2WQ S53ZO"))
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(service.lookup, "resolve", return_value={"N2WQ": "FN21", "S53ZO": "JN86CQ", "ZZ1XX": None}), \
                patch.object(service.engine, "predict", return_value=records), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            self.assertEqual(app.batch_file(service, io.StringIO(data), 24), 1)
        result = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(len(result), 3 * 216)
        self.assertEqual([row["tx"]["callsign"] for row in result[::216]], ["N2WQ", "S53ZO", "N2WQ"])
        self.assertEqual(result[-1]["band"], 8)
        self.assertEqual(result[0]["weight_lp_pct"], 37)
        self.assertNotIn("weight_lp", result[0])
        self.assertIsInstance(result[0]["tx"]["lat"], int)
        self.assertIn("Line 2", stderr.getvalue())
        self.assertIn("ZZ1XX: no SH6 location", stderr.getvalue())
        self.assertIn("Line 4", stderr.getvalue())

    def test_terminal_whole_numbers(self):
        station = {"callsign": "S53ZO", "grid": "JN86CQ", "lat": 46.69, "lon": 16.21}
        raw = dict(tx=station, rx=station, time_utc="2026-12-04T20:08:09.818715Z", band="20m", freq_mhz=14.18,
                   model="v4.4", upstream_revision="a"*40, weather={"values": [2.5, 3.5, True, -0.3]}, snr_sp_db=-10.7,
                   sigma_sp_db=3.1, lp_evaluated=True, snr_lp_db=-20.2, sigma_lp_db=4.4,
                   snr_total_db=-10.3, sigma_total_db=3.2, weight_lp=0.37)
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            app.print_forecast([raw])
        self.assertIn("JN86CQ  (47, 16)", stdout.getvalue())
        self.assertIn('{"values": [2, 4, true, 0]}', stdout.getvalue())
        header, line = stdout.getvalue().splitlines()[-2:]
        values = ["04/12/26-20Z", "20m", "14", "-11", "3", "True", "-20", "4", "-10", "3", "37%"]
        labels = ["UTC", "Band", "MHz", "SP SNR", "SP sigma", "LP used", "LP SNR",
                  "LP sigma", "Total SNR", "Total sigma", "LP weight"]
        self.assertEqual(line.split(), values)
        for label, value in zip(labels, values):
            self.assertTrue(line.startswith(value, header.index(label)))
        self.assertEqual(raw["weight_lp"], 0.37)

    def test_interactive_recovers_and_accepts_repeated_submissions(self):
        service = app.Predictor()
        self.addCleanup(service.close)
        stdin = io.StringIO("N2WQ S53ZO\nN2WQ S53ZO\n")
        stderr = io.StringIO()
        with patch.object(sys, "stdin", stdin), contextlib.redirect_stderr(stderr), \
                patch.object(service, "predict", side_effect=[app.PredictionError("unknown"), [{}], [{}]]) as predict, \
                patch.object(app, "print_forecast") as display:
            self.assertEqual(app.interactive(service, ["X9XX", "S53ZO"], 1), 0)
        self.assertIn("unknown", stderr.getvalue())
        self.assertEqual(predict.call_count, 3)
        self.assertEqual(display.call_count, 2)

    def test_close_during_lookup_cannot_start_engine(self):
        service = app.Predictor()
        self.addCleanup(service.close)

        def during_lookup(_calls):
            service.close()
            return {"N2WQ": "FN21", "S53ZO": "JN86CQ"}

        with patch.object(service.lookup, "resolve", side_effect=during_lookup), patch.object(app.subprocess, "Popen") as start:
            with self.assertRaisesRegex(app.PredictionError, "closed"):
                service.predict("N2WQ", "S53ZO", 1)
            start.assert_not_called()

    def test_lookup_deadline_reaps_worker_even_before_http_returns(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp, "blocked.py")
            script.write_text("import time\ntime.sleep(60)\n")
            children = []
            launch = subprocess.Popen

            def start(*args, **kwargs):
                proc = launch(*args, **kwargs)
                children.append(proc)
                return proc

            lookup = app.Lookup()
            with patch.object(app, "__file__", str(script)), patch.object(app, "LOOKUP_TIMEOUT", 0.1), \
                    patch.object(app.subprocess, "Popen", side_effect=start):
                with self.assertRaisesRegex(app.PredictionError, "timed out"):
                    lookup.resolve(["S53ZO"])
            self.assertIsNotNone(children[0].poll())
            self.assertIsNone(lookup.process)
            lookup.close()

    def test_utc_date_validation(self):
        at = app.parse_at("29/02/2024 03:13", 24)
        self.assertEqual(at, datetime(2024, 2, 29, 3, 13, tzinfo=timezone.utc))
        for text in ("02/29/2024 03:13", "29/02/2023 03:13", "29/2/2024 03:13",
                     "29/02/2024 24:00", "29/02/2024 03:60", "01/01/9999 00:00"):
            with self.subTest(text=text), self.assertRaises(app.PredictionError):
                app.parse_at(text)
        with self.assertRaisesRegex(app.PredictionError, "entire historical window"):
            app.check_history_window(datetime.now(timezone.utc) - timedelta(minutes=5), 2)

    def test_historical_request_and_batch_overrides(self):
        service = app.Predictor(batch=True)
        self.addCleanup(service.close)
        default = app.parse_at("01/12/2024 01:15")
        override = app.parse_at("02/12/2024 10:36")
        weather = {"observations": [], "sources": {"speed": "offline"}}
        def result(tx, rx, hours, historical):
            return [dict(weight_lp=0.37, upstream_revision="a"*40,
                         weather={"fallback_inputs": ["Vsw"], "mode": "historical"},
                         time_utc=historical["at"])] * (9 * hours)
        rows = "A1 B2\nA1 C3 02/12/2024 10:36\nA1 C3 31/02/2024 10:36\nA1 B2\n"
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(app, "BATCH_PAIRS", 1), patch.object(service.lookup, "resolve",
                side_effect=[{"A1": "JN86", "B2": "FN21"}, {"C3": "JN76"}]) as lookup, \
                patch.object(service.archive, "fetch", return_value=weather) as fetch, \
                patch.object(service.engine, "predict", side_effect=result) as engine, \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            self.assertEqual(app.batch_file(service, io.StringIO(rows), 1, default), 1)
        self.assertEqual([x.args[0] for x in lookup.call_args_list], [["A1", "B2"], ["C3"]])
        self.assertEqual([x.args[0] for x in fetch.call_args_list], [default, override, default])
        self.assertEqual(engine.call_args_list[1].args[3], dict(weather, at="2024-12-02T10:36:00Z"))
        result_rows = [json.loads(v) for v in stdout.getvalue().splitlines()]
        self.assertEqual(len(result_rows), 27)
        self.assertEqual(result_rows[9]["requested_at_utc"], "2024-12-02T10:36:00Z")
        self.assertEqual(result_rows[9]["weather"]["fallback_inputs"], ["Vsw"])
        self.assertEqual(app.fallback_label(result_rows[9]["weather"]), "Weather fallback used for solar-wind speed")
        self.assertIn("Line 3", stderr.getvalue())

    def test_batch_fails_cleanly_when_historical_cache_is_full(self):
        service = app.Predictor(batch=True)
        self.addCleanup(service.close)
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(app, "Predictor", return_value=service), \
                patch.object(app.updater, "update_notice", return_value=""), \
                patch.object(service.lookup, "resolve", return_value={"A1": "JN86", "B2": "FN21"}), \
                patch.object(service.archive, "fetch", side_effect=ValueError("cache disk full")), \
                patch.object(sys, "stdin", io.StringIO("A1 B2 29/11/2024 03:13\n")), \
                contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(stdout):
            self.assertEqual(app.main(["--batch", "-"]), 2)
        self.assertIn("cache disk full", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())
        self.assertEqual(stdout.getvalue(), "")

    def test_shared_gui_date_and_model_management_dispatch(self):
        # The GUI module is optional, even when exercising CLI management commands.
        with patch.object(app.updater, "command", return_value=0) as cmd:
            self.assertEqual(app.main(["update"]), 0)
            cmd.assert_called_once_with("update")
        service = Mock()
        fake_gui = Mock()
        fake_gui.run.return_value = 0
        with patch.dict(sys.modules, {"gui": fake_gui}), patch.object(app, "Predictor", return_value=service), \
                patch.object(app.updater, "update_notice", return_value="New compatible engine"), \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(app.main(["--gui", "--at", "29/02/2024 01:00"]), 0)
        self.assertIn("New compatible engine", stderr.getvalue())
        fake_gui.run.assert_called_once_with(service, 1, at=app.parse_at("29/02/2024 01:00"), notice="New compatible engine")
        service.close.assert_called_once()

    def test_failed_helper_can_restart_for_gui_but_ends_frozen_batch(self):
        locations = {"N2WQ": "FN21", "S53ZO": "JN86CQ"}
        for batch in (False, True):
            with self.subTest(batch=batch), tempfile.TemporaryDirectory() as tmp:
                script = Path(tmp, "fake_engine.py")
                marker = Path(tmp, "started")
                script.write_text("import sys, pathlib, json\n"
                                  "marker=pathlib.Path(sys.argv[1])\n"
                                  "for line in sys.stdin:\n"
                                  "    if not marker.exists():\n"
                                  "        marker.touch()\n"
                                  "        sys.exit(1)\n"
                                  "    print(json.dumps({'records':[{}]*9}), flush=True)\n")
                service = app.Predictor(batch=batch)
                launch = subprocess.Popen
                def start(_cmd, **kwargs):
                    return launch([sys.executable, str(script), str(marker)], **kwargs)
                try:
                    with patch.object(app.subprocess, "Popen", side_effect=start), patch.dict(app.os.environ, SONDAML_ENGINE="test-engine"):
                        with self.assertRaises(app.EngineError if batch else app.PredictionError):
                            service.predict("N2WQ", "S53ZO", 1, locations)
                        if not batch:
                            self.assertEqual(len(service.predict("N2WQ", "S53ZO", 1, locations)), 9)
                finally:
                    service.close()


if __name__ == "__main__":
    unittest.main()
