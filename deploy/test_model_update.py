"""Private temporary releases exercise the production coordinator state transitions."""
import fcntl
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import model_update as m


class SimulatedPowerLoss(BaseException):
    pass


class FakeOps:
    def __init__(self, root, revision):
        self.root = root
        self.sha = revision
        self.running = revision
        self.events = []
        self.bad_public = set()
        self.fail_build = False
        self.crash_at = None
        self.next_manifest = None

    def verify_installation(self, *, verify_compiler=False):
        pass

    def cleanup_work(self):
        self.events.append("clean")

    def manifest(self):
        if isinstance(self.sha, Exception):
            raise self.sha
        return self.sha

    def service(self, action):
        self.events.append(action)
        self.running = (m.read_json(self.root / "current/tested-model.json")["upstream_revision"]
                        if action == "start" else None)
        if action == self.crash_at:
            self.crash_at = None
            raise SimulatedPowerLoss

    def verify_local(self, revision):
        self.events.append(("local", revision))
        if self.running != revision:
            raise m.UpdateError("wrong PID/revision")

    def verify_public(self, revision):
        self.events.append(("public", revision))
        if revision != self.running or revision in self.bad_public:
            raise m.UpdateError("wrong public prediction")

    def build(self, old, target, destination):
        self.events.append(("build", old, target))
        if self.fail_build:
            raise m.UpdateError("failed ancestry/parity check")
        destination.write_bytes(target.encode())
        if self.next_manifest:
            self.sha = self.next_manifest


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        src = self.root / "updater/client"
        src.mkdir(parents=True)
        for helper in ("api_archive.py", "archive_weather.py"):
            (src / helper).write_text(helper)
        self.old = "1" * 40
        self.new = "2" * 40
        old = self.root / "releases/initial"
        old.mkdir(parents=True)
        (old / "sondaml-engine").write_text(self.old)
        m.shutil.copytree(src, old / "client")
        m.atomic_json(old / "tested-model.json", {"upstream_revision": self.old})
        self.initial = m.digest(old / "sondaml-engine")
        (self.root / "updater/adapter.json").write_text(json.dumps({
            "initial_release": self.initial, "adapter_revision": "a" * 40}))
        self.initial_path = old.with_name(self.initial)
        old.rename(self.initial_path)
        (self.root / "current").symlink_to(self.initial_path)
        self.ops = FakeOps(self.root, self.old)
        self.ctl = m.Controller(self.root, self.ops)

    def test_unrehearsed_generation_blocks_timer_and_manual_retry(self):
        with patch.object(self.ops, "verify_installation", side_effect=m.UpdateError("rehearsal required")):
            for action, revision in (("update", None), ("retry", self.new)):
                with self.assertRaisesRegex(m.UpdateError, "rehearsal required"):
                    self.ctl.run(action, revision)
            self.assertEqual(self.ops.events, [])
            self.assertEqual(self.ctl.run("recover-boot"), "no pending model transaction")

    def test_recheck_complete_toolchain_before_build(self):
        def verify(*, verify_compiler=False):
            if verify_compiler:
                raise m.UpdateError("compiler changed")
        with patch.object(self.ops, "verify_installation", side_effect=verify):
            self.assertIn("up to date", self.ctl.run("update"))
            self.ops.sha = self.new
            with self.assertRaisesRegex(m.UpdateError, "compiler changed"):
                self.ctl.run("update")
        self.assertNotIn("stop", self.ops.events)
        self.assertFalse(any(isinstance(event, tuple) and event[0] == "build" for event in self.ops.events))

    def test_equal_health_skips_build_and_restart(self):
        self.assertIn("up to date", self.ctl.run("update"))
        self.assertEqual(self.ops.events, ["clean", ("local", self.old)])
        self.ops.running = self.new
        with self.assertRaises(m.UpdateError):
            self.ctl.run("update")
        self.assertNotIn("stop", self.ops.events)

    def test_tampered_helper_rejected_even_on_noop(self):
        (self.initial_path / "client/api_archive.py").write_text("different")
        with self.assertRaisesRegex(m.UpdateError, "pinned"):
            self.ctl.run("update")

    def test_unavailable_malformed_and_changed_manifest_never_stop_service(self):
        for target in (m.UpdateError("offline"), "../bad", self.new):
            with self.subTest(target=target):
                self.ops.sha = target
                self.ops.next_manifest = "c" * 40
                with self.assertRaises(m.UpdateError):
                    self.ctl.run("update")
                self.assertEqual(self.ctl.active(), self.initial)
                self.assertNotIn("stop", self.ops.events)

    def test_failed_build_preserves_running_service(self):
        self.ops.sha = self.new
        self.ops.fail_build = True
        with self.assertRaises(m.UpdateError):
            self.ctl.run("update")
        self.assertEqual(self.ops.running, self.old)
        self.assertFalse(self.ctl.journal.exists())
        self.assertNotIn("stop", self.ops.events)

    def test_atomic_switch_and_bounded_retention(self):
        earlier = []
        for n in "234":
            self.ops.sha = n * 40
            prev = self.ctl.active()
            self.assertIn("activated", self.ctl.run("update"))
            earlier.append(self.ctl.active())
            self.assertEqual(self.ops.running, self.ops.sha)
            self.assertEqual(m.read_json(self.ctl.retain), {"release": prev})
            self.assertTrue((self.ctl.releases / prev).exists())
        self.assertFalse((self.ctl.releases / earlier[0]).exists())
        self.assertTrue(self.initial_path.exists())
        self.assertFalse(self.ctl.journal.exists())

    def test_public_failure_restarts_old_service_and_verifies_it(self):
        self.ops.sha = self.new
        self.ops.bad_public.add(self.new)
        with self.assertRaisesRegex(m.UpdateError, "public prediction"):
            self.ctl.run("update")
        self.assertFalse(self.ctl.journal.exists())
        self.assertEqual(self.ctl.active(), self.initial)
        self.assertEqual(self.ops.events[-4:], ["stop", "start", ("local", self.old), ("public", self.old)])

    def test_failed_rollback_check_keeps_journal_for_repair(self):
        self.ops.sha = self.new
        self.ops.bad_public.update((self.new, self.old))
        with self.assertRaises(m.UpdateError):
            self.ctl.run("update")
        self.assertTrue(self.ctl.journal.exists())
        self.assertEqual(self.ops.running, self.old)
        self.ops.bad_public.clear()
        self.assertIn("restored", self.ctl.run("repair"))
        self.assertFalse(self.ctl.journal.exists())

    def test_interrupt_after_stop_and_before_or_after_switch(self):
        for action in ("stop", "start"):
            with self.subTest(action=action):
                self.ops.sha = self.new
                self.ops.crash_at = action
                with self.assertRaises(SimulatedPowerLoss):
                    self.ctl.run("update")
                self.assertTrue(self.ctl.journal.exists())
                self.ops.running = None
                self.ops.events.clear()
                self.assertIn("boot", self.ctl.run("recover-boot"))
                self.assertEqual(self.ops.events, [])  # pre-service; no nested systemd transaction
                self.assertEqual(self.ctl.active(), self.initial)
                self.ops.service("start")
                self.assertIn("restored", self.ctl.run("update"))
                self.assertEqual(self.ops.running, self.old)
                self.assertFalse(self.ctl.journal.exists())

    def test_concurrent_updater_fails_before_network(self):
        with (self.root / ".model-update.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                self.ctl.run("update")
        self.assertEqual(self.ops.events, [])

    def test_idle_boot_and_repair_are_independent_of_policy(self):
        path = self.root / "updater/adapter.json"
        path.unlink()
        for policy in (None, b"{"):
            if policy is not None:
                path.write_bytes(policy)
            for action in ("repair", "recover-boot"):
                ctl = m.Controller(self.root, self.ops)
                self.assertIn("no pending", ctl.run(action))
                self.assertEqual(self.ops.events, [])
            with self.assertRaises((ValueError, FileNotFoundError)):
                m.Controller(self.root, self.ops).run("update")
        m.atomic_json(self.ctl.journal, {"previous": self.initial, "candidate": "a"*64,
                                        "retained_before": None})
        with self.assertRaises(ValueError):
            m.Controller(self.root, self.ops).run("recover-boot")
        self.assertTrue(self.ctl.journal.exists())
        self.assertEqual(self.ctl.active(), self.initial)

    def test_single_delayed_retry_then_hold_and_manual_override(self):
        self.ops.sha = self.new
        self.ops.bad_public.add(self.new)
        with patch.object(m.time, "time", return_value=1000) as clock:
            with self.assertRaisesRegex(m.UpdateError, "public prediction"):
                self.ctl.run("update")
            first = self.ctl.retry_state(self.new)
            self.assertEqual((first["failed_cutovers"], first["failed_at"], first["stage"]),
                             (1, 1000, "public prediction"))
            self.assertEqual(first["reason"], "UpdateError")
            clock.return_value += 6 * 3600 - 1
            self.ops.events.clear()
            self.assertIn("cooldown", self.ctl.run("update"))
            self.assertNotIn("stop", self.ops.events)
            self.assertFalse(any(isinstance(e, tuple) and e[0] == "build" for e in self.ops.events))
            clock.return_value += 1
            # A broken build must not consume the remaining cutover attempt.
            self.ops.fail_build = True
            with self.assertRaisesRegex(m.UpdateError, "parity"):
                self.ctl.run("update")
            self.assertEqual(self.ctl.retry_state(self.new), first)
            self.ops.fail_build = False
            with self.assertRaisesRegex(m.UpdateError, "public prediction"):
                self.ctl.run("update")
            self.assertEqual(self.ctl.retry_state(self.new)["failed_cutovers"], 2)
            clock.return_value += 365 * 86400
            self.ops.events.clear()
            self.assertIn("held", self.ctl.run("update"))
            with self.assertRaisesRegex(m.UpdateError, "currently tested"):
                self.ctl.run("retry", "f"*40)
            self.assertNotIn("stop", self.ops.events)
            self.assertFalse(any(isinstance(e, tuple) and e[0] == "build" for e in self.ops.events))
            self.ops.bad_public.clear()
            self.assertIn("activated", self.ctl.run("retry", self.new))
            self.assertIsNone(self.ctl.retry_state(self.new))

    def test_new_target_and_adapter_have_independent_retry_budgets(self):
        self.ops.sha = self.new
        self.ops.bad_public.add(self.new)
        with self.assertRaises(m.UpdateError):
            self.ctl.run("update")
        original = self.ctl.retry_state(self.new)
        self.ops.sha = "c"*40
        self.assertIn("activated", self.ctl.run("update"))
        self.assertEqual(self.ctl.retry_state(self.new), original)
        # Re-pinning to a valid new adapter for the current release gives it its own key.
        m.atomic_json(self.root / "updater/adapter.json",
                      dict(initial_release=self.ctl.active(), adapter_revision="b"*40))
        self.ops.sha = self.new
        self.ops.bad_public.clear()
        self.assertIn("activated", self.ctl.run("update"))
        self.assertIsNone(self.ctl.retry_state(self.new))

    def test_recovery_charges_only_selected_candidate_exactly_once(self):
        self.ops.sha = self.new
        self.ops.crash_at = "stop"
        with self.assertRaises(SimulatedPowerLoss):
            self.ctl.run("update")
        self.ctl.run("recover-boot")
        self.ops.service("start")
        self.ctl.run("repair")
        self.assertIsNone(self.ctl.retry_state(self.new))

        # Simulate both a power failure before durable rollback bookkeeping and
        # a failure immediately after writing the cooldown, before journal removal.
        self.ops.crash_at = "start"
        with self.assertRaises(SimulatedPowerLoss):
            self.ctl.run("update")
        real_write = m.atomic_json
        def crash_on_failure_intent(path, state):
            if path == self.ctl.journal and "failure" in state:
                raise SimulatedPowerLoss
            real_write(path, state)
        with patch.object(m, "atomic_json", side_effect=crash_on_failure_intent):
            with self.assertRaises(SimulatedPowerLoss):
                self.ctl.run("recover-boot")
        self.assertNotEqual(self.ctl.active(), self.initial)
        with patch.object(m.time, "time", return_value=2000):
            self.ctl.run("recover-boot")
        self.assertEqual(self.ctl.active(), self.initial)
        pending = m.read_json(self.ctl.journal)["failure"]
        self.assertEqual((pending["failed_cutovers"], pending["failed_at"]), (1, 2000))
        self.ctl.run("recover-boot")
        self.ops.service("start")
        with patch.object(self.ctl, "clear_journal", side_effect=SimulatedPowerLoss):
            with self.assertRaises(SimulatedPowerLoss):
                self.ctl.run("repair")
        self.assertEqual(self.ctl.retry_state(self.new), pending)
        self.ctl.run("repair")
        self.assertEqual(self.ctl.retry_state(self.new), pending)
        self.assertFalse(self.ctl.journal.exists())

    def test_interrupted_second_cutover_keeps_hold_across_multiple_boots(self):
        self.ops.sha = self.new
        self.ops.bad_public.add(self.new)
        with patch.object(m.time, "time", return_value=2000) as clock:
            with self.assertRaises(m.UpdateError):
                self.ctl.run("update")
            clock.return_value += 6 * 3600
            self.ops.crash_at = "start"
            with self.assertRaises(SimulatedPowerLoss):
                self.ctl.run("update")
            self.ctl.run("recover-boot")
            clock.return_value += 86400
            self.ctl.run("recover-boot")
            self.ops.service("start")
            self.assertIn("restored", self.ctl.run("update"))
            marker = self.ctl.retry_state(self.new)
            self.assertEqual((marker["failed_cutovers"], marker["failed_at"]), (2, 23600))
            self.ops.events.clear()
            self.assertIn("held", self.ctl.run("update"))
            self.assertEqual(self.ops.events, ["clean", ("local", self.old)])

    def test_v9_transaction_restores_without_inventing_retry_history(self):
        self.ops.sha = self.new
        self.ops.crash_at = "start"
        with self.assertRaises(SimulatedPowerLoss):
            self.ctl.run("update")
        tx = m.read_json(self.ctl.journal)
        legacy = {key: tx[key] for key in ("previous", "candidate", "retained_before")}
        m.atomic_json(self.ctl.journal, legacy)
        self.ctl.run("recover-boot")
        self.ops.service("start")
        self.ctl.run("repair")
        self.assertEqual(self.ctl.active(), self.initial)
        self.assertIsNone(self.ctl.retry_state(self.new))


class ImportTests(unittest.TestCase):
    def test_import_only_regular_builder_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p = root / "sondaml-engine"
            out = root / "imported"
            p.symlink_to("/etc/passwd")
            with self.assertRaises(OSError):
                m.import_binary(root, out, os.getuid())
            p.unlink()
            os.mkfifo(p)
            with self.assertRaises(m.UpdateError):
                m.import_binary(root, out, os.getuid())
            p.unlink()
            p.write_bytes(b"engine")
            os.link(p, root / "another")
            with self.assertRaises(m.UpdateError):
                m.import_binary(root, out, os.getuid())
            (root / "another").unlink()
            with self.assertRaises(m.UpdateError):
                m.import_binary(root, out, os.getuid()+1)
            m.import_binary(root, out, os.getuid())
            self.assertEqual(out.read_bytes(), b"engine")
            self.assertEqual(out.stat().st_mode & 0o777, 0o755)

    def test_scratch_cleanup_distinguishes_active_jobs_from_stale_jobs(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(m, "WORK", Path(tmp)):
            stale = m.WORK / "job-update-a"
            busy = m.WORK / "job-update-b"
            other = m.WORK / "job-rehearsal"
            for d in (stale, busy, other):
                d.mkdir()

            def system(args, **kwargs):
                if args[0] == "findmnt":
                    return "tmpfs"
                return "active" if args[-1] == "sondaml-model-job-update-b-verify.service" else "inactive"
            with patch.object(m.subprocess, "check_output", side_effect=system), \
                    patch.object(m.shutil, "disk_usage", return_value=m.shutil._ntuple_diskusage(1024, 20, 1004)):
                m.System().cleanup_work()
            self.assertFalse(stale.exists())
            self.assertTrue(busy.is_dir())
            self.assertTrue(other.is_dir())


class ProbeTests(unittest.TestCase):
    def test_public_429_can_clear_after_full_busy_window(self):
        fake_time = [0]
        def probe(url, pair, timeout):
            if fake_time[0] < 90:
                raise m.TransientProbeError("HTTP 429")
            return {"upstream_revision": "new", "weather": {"w": {}}, "results": [
                {"predictions": [{"band": "20m", "snr_total_db": -1, "sigma_total_db": 2, "weather_id": "w"}]}]}
        def sleep(seconds):
            fake_time[0] += seconds
        with patch.object(m.time, "monotonic", side_effect=lambda: fake_time[0]), \
                patch.object(m.time, "sleep", side_effect=sleep), patch.object(m.System, "http", side_effect=probe):
            m.System().verify_public("new")
            self.assertEqual(fake_time[0], 90)
            with self.assertRaisesRegex(m.UpdateError, "revision"):
                m.System().verify_public("unexpected")
            self.assertEqual(fake_time[0], 90)

    def test_permanent_busy_is_bounded(self):
        clock = [0]
        with patch.object(m.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(m.time, "sleep", side_effect=lambda s: clock.__setitem__(0, clock[0]+s)), \
                patch.object(m.System, "http", side_effect=m.TransientProbeError("busy")):
            with self.assertRaisesRegex(m.UpdateError, "deadline"):
                m.System().verify_public("old")
        self.assertEqual(clock[0], 100)


if __name__ == "__main__":
    unittest.main()
