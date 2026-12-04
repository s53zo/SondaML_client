"""Exercise the desktop entry points when a Tk display is available."""

from datetime import datetime, timezone
import json
import threading
import time
import unittest

try:
    import tkinter as tk
except ImportError:
    tk = None

if tk is not None:
    from gui import PredictionWindow


class TestService:
    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.closed = False
        self.calls = []

    @staticmethod
    def parse_at(text, hours):
        from app import Predictor
        return Predictor.parse_at(text, hours)

    @staticmethod
    def fallback_label(weather):
        from app import Predictor
        return Predictor.fallback_label(weather)

    def predict(self, tx, rx, hours, *, at=None):
        self.calls.append((tx, rx, hours, at))
        self.started.set()
        try:
            if rx == "MISSING":
                raise ValueError(f"No location for {rx}")
            if not self.release.wait(3):
                raise TimeoutError("timed out")
            return [
                {"tx": {"callsign": tx, "grid": "JN76"},
                 "rx": {"callsign": rx, "grid": "EN91"},
                 "time_utc": "2020-06-18T12:00:00Z", "band": band,
                 "upstream_revision": "a" * 40,
                 "freq_mhz": freq, "snr_total_db": -10.234,
                 "sigma_total_db": 6.78, "weight_lp": 0.37,
                 "weather": {"status": "fallback", "fallback_inputs": ["Vsw"]}}
                for band, freq in [("20m", 14.18), ("10m", 28.85)]
            ]
        finally:
            self.finished.set()

    def close(self):
        self.closed = True
        self.release.set()


@unittest.skipIf(tk is None, "Tk bindings unavailable")
class PredictionWindowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.tk_root = tk.Tk()
        except tk.TclError as exc:
            raise unittest.SkipTest(f"Tk display unavailable: {exc}") from exc
        cls.tk_root.withdraw()
        cls.addClassCleanup(cls.tk_root.destroy)

    def setUp(self):
        self.service = TestService()
        root = tk.Toplevel(self.tk_root)
        self.window = PredictionWindow(root, self.service, 24)
        root.update()
        self.addCleanup(self.window.close)
        self.window.tx.insert(0, "S53ZO")

    def wait_for_result(self):
        deadline = time.monotonic() + 4
        while self.window.pending and time.monotonic() < deadline:
            self.window.root.update()
            time.sleep(0.01)
        self.assertFalse(self.window.pending)

    def test_retry_and_inspect_complete_result(self):
        window = self.window
        window.rx.insert(0, "MISSING")
        window.submit_button.invoke()
        self.wait_for_result()
        self.assertIn("MISSING", window.status.get())
        self.assertEqual(window.table.get_children(), ())

        window.rx.delete(0, "end")
        window.rx.insert(0, "N2WQ")
        self.service.release.set()
        window.submit_button.invoke()
        self.wait_for_result()
        self.assertEqual(self.service.calls, [
            ("S53ZO", "MISSING", 24, None), ("S53ZO", "N2WQ", 24, None),
        ])
        self.assertIn("S53ZO (JN76)", window.status.get())
        self.assertEqual(len(window.table.get_children()), 2)
        window.table.selection_set("1")
        window.root.update()
        selected = json.loads(window.detail.get("1.0", "end"))
        self.assertEqual(selected, window.records[1])
        self.assertEqual(selected["band"], "10m")
        self.assertEqual(selected["weight_lp_pct"], 37)
        self.assertNotIn("weight_lp", selected)
        self.assertEqual(window.table.set("1", "lp"), "37%")
        self.assertEqual(window.table.set("1", "snr"), "-10")
        self.assertEqual(selected["weather"]["status"], "fallback")
        self.assertIn("solar-wind speed", window.record_info.get().lower())
        self.assertIn("a" * 12, window.record_info.get())
        self.assertEqual(window.table.set("1", "time"), "18/06/2020 12:00")

    def test_historical_validation_and_switch_to_live(self):
        window = self.window
        self.assertTrue(window.date.instate(["disabled"]))
        window.rx.insert(0, "N2WQ")
        window.when.set("Historical")
        window.set_period()
        self.assertFalse(window.date.instate(["disabled"]))
        window.date.insert(0, "31/02/2020")
        window.time.insert(0, "03:13")
        window.submit()
        self.assertFalse(window.pending)
        self.assertFalse(self.service.calls)
        self.assertIn("Invalid UTC date", window.status.get())
        window.date.delete(0, "end")
        window.date.insert(0, "31/12/9999")
        window.submit()
        self.assertFalse(window.pending)
        self.assertIn("past", window.status.get())

        window.date.delete(0, "end")
        window.date.insert(0, "29/11/2020")
        self.service.release.set()
        window.submit()
        self.wait_for_result()
        self.assertEqual(self.service.calls[-1][-1], datetime(2020, 11, 29, 3, 13, tzinfo=timezone.utc))
        window.when.set("Now")
        window.set_period()
        window.submit()
        self.wait_for_result()
        self.assertIsNone(self.service.calls[-1][-1])

    def test_initial_historical_time_and_update_notice(self):
        extra_root = tk.Toplevel(self.window.root)
        initial = datetime(2019, 2, 1, 4, 8, tzinfo=timezone.utc)
        notice = "A tested model is available. Run sondaml update."
        extra = PredictionWindow(extra_root, self.service, 1, at=initial, notice=notice)
        extra_root.update()
        self.addCleanup(extra.close)
        self.assertEqual(extra.when.get(), "Historical")
        self.assertEqual(extra.date.get(), "01/02/2019")
        self.assertEqual(extra.time.get(), "04:08")
        self.assertTrue(any(str(w.cget("text")) == notice for w in extra_root.pack_slaves()
                            if "text" in w.keys()))

    def test_window_closes_while_request_is_pending(self):
        window = self.window
        window.rx.insert(0, "N2WQ")
        window.submit()
        self.assertTrue(self.service.started.wait(1))
        self.assertTrue(window.submit_button.instate(["disabled"]))
        window.submit()
        window.root.update()
        window.close()
        self.assertTrue(self.service.closed)
        self.assertTrue(self.service.finished.wait(1))
        self.assertEqual(len(self.service.calls), 1)


if __name__ == "__main__":
    unittest.main()
