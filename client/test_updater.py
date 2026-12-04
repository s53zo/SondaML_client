import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import updater


BASE = "1" * 40
NEW = "2" * 40


class UpdateTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.directory = Path(work.name)
        env = patch.dict(os.environ, {"SONDAML_HOME": work.name})
        env.start()
        self.addCleanup(env.stop)

    def fake_build(self, sha, upstream, work):
        exe = work / "engine"
        exe.write_text(sha)
        return exe

    def install_base(self):
        with patch.object(updater, "fetch_source"), patch.object(updater, "build_engine", self.fake_build):
            return updater.install("install")

    def test_build_uses_pinned_mode_calibration_and_rejects_malformed_values(self):
        config = self.directory / "fixture.yaml"
        text = """mode_thresholds:
  cw:
    high: -1
    unlikely: -13.5
  ft8:
    unlikely: -26
prop_prior_fallback:
  snr_offset_db: -0.5
  mode_snr_offsets_db:
    cw: 7  # global correction applies too
"""
        config.write_text(text)
        source = updater.mode_source(config)
        self.assertIn('"CW": {offsetDB: 6.5, thresholdDB: -13.5}', source)
        self.assertIn('"FT8": {offsetDB: -0.5, thresholdDB: -26.0}', source)
        for malformed in (text.replace("cw: 7", "cw: .nan"), text.replace("unlikely: -26", "closed: -26"),
                          text.replace("cw: 7", "cw: 6\n    cw: 7"), text.replace("cw: 7", "cw: 1e99999"),
                          text.replace("cw: 7", "cw: 20.25"), text.replace("cw: 7", "ft4: 0\n    cw: 7")):
            config.write_text(malformed)
            with self.assertRaises(updater.UpdateError):
                updater.mode_source(config)

    def test_bad_revision_refused_before_fetch(self):
        for unsafe in ("main", "../../../bad", ";echo unsafe", "A"*40, ""):
            with self.subTest(unsafe=unsafe), self.assertRaises(updater.UpdateError):
                updater.revision({"upstream_revision": unsafe})

    def test_concurrent_update_does_not_replace_active(self):
        sha = self.install_base()
        # Hold the real OS lock in a different process as a concurrent installer.
        code = ("import sys, updater\nwith updater.install_lock(updater.home()):\n"
                " print('locked', flush=True)\n sys.stdin.readline()")
        with subprocess.Popen([sys.executable, "-c", code], cwd=updater.ROOT / "client",
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as other:
            try:
                self.assertEqual(other.stdout.readline().strip(), "locked")
                with self.assertRaisesRegex(updater.UpdateError, "running"):
                    updater.install("update")
            finally:
                other.communicate("\n", timeout=5)
        self.assertEqual(Path(updater.engine_path()).read_text(), sha)

    def test_failure_retains_last_good_binary_and_state(self):
        sha = self.install_base()
        state = (self.directory / "active.json").read_bytes()
        with patch.object(updater, "remote_revision", return_value=NEW), patch.object(updater, "fetch_source"), \
                patch.object(updater, "build_engine", side_effect=updater.UpdateError("parity failed")), \
                self.assertRaisesRegex(updater.UpdateError, "parity failed"):
            updater.install("update")
        self.assertEqual(Path(updater.engine_path()).read_text(), sha)
        self.assertEqual((self.directory / "active.json").read_bytes(), state)

    def test_new_engine_activated_even_if_notice_write_fails(self):
        self.install_base()
        previous = Path(updater.engine_path())
        original_write = updater.write_state

        def write(path, data):
            if path.name == "notice.json":
                raise OSError("notice unavailable")
            original_write(path, data)

        with patch.object(updater, "remote_revision", return_value=NEW), patch.object(updater, "fetch_source"), \
                patch.object(updater, "build_engine", self.fake_build), patch.object(updater, "write_state", write):
            self.assertEqual(updater.install("update"), NEW)
        self.assertEqual(Path(updater.engine_path()).read_text(), NEW)
        self.assertTrue(previous.is_file())

    def test_under_offline_conditions_active_engine_still_available(self):
        sha = self.install_base()
        with patch.object(updater, "remote_revision", side_effect=updater.UpdateError("offline")) as network:
            self.assertEqual(updater.update_notice(), "")
            self.assertEqual(updater.update_notice(), "")
            self.assertEqual(Path(updater.engine_path()).read_text(), sha)
            network.assert_called_once()

    def test_notice_for_new_manifest_does_not_change_active(self):
        sha = self.install_base()
        with patch.object(updater, "remote_revision", return_value=NEW):
            self.assertIn("sondaml update", updater.update_notice())
        self.assertEqual(Path(updater.engine_path()).read_text(), sha)


if __name__ == "__main__":
    unittest.main()
