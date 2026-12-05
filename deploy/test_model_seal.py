"""Contracts between the root coordinator, clean compiler and sealed verifier."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import model_update as coordinator
import model_worker as worker


class BuildIsolationTests(unittest.TestCase):
    def test_test_workspace_changes_cannot_feed_the_final_compile(self):
        with tempfile.TemporaryDirectory() as tmp:
            job = Path(tmp)
            prepared, test, compile_dir = [job / n for n in ("prepare", "test", "compile")]
            for d in (prepared / "adapter", prepared / "upstream", test, compile_dir):
                d.mkdir(parents=True)
            pinned = prepared / "adapter/main.go"
            pinned.write_text("original")
            def run(args, cwd):
                if "test" in args:
                    (test / "adapter/main.go").write_text("disposable test output")
                    (test / "gocache-marker").touch()
                    name = "TestGoldenParity1000Vectors" if cwd.name == "upstream" else "TestAdapterGoldenReference"
                    return '{"Action":"pass","Test":"%s"}' % name
                self.assertEqual(cwd, prepared / "adapter")
                self.assertEqual((cwd / "main.go").read_text(), "original")
                self.assertEqual(Path(args[-2]).parent, compile_dir)
                self.assertFalse((compile_dir / "gocache-marker").exists())
            with patch.object(worker, "check_sources"), patch.object(worker.updater, "run", side_effect=run), patch.dict(os.environ):
                worker.test_sources(test, prepared, "a"*40)
                worker.compile_final(compile_dir, prepared, "a"*40)
            self.assertEqual((test / "adapter/main.go").read_text(), "disposable test output")

    def test_each_offline_phase_gets_unique_work_and_readonly_source(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(coordinator, "WORK", Path(tmp)):
            job = Path(tmp) / "job-update-fixture"
            job.mkdir()
            sealed = Path(tmp) / "root-owned-staging"
            sealed.write_bytes(b"fixture")
            for phase in ("test", "compile", "sealed"):
                cmd = coordinator.worker_command([phase, "a"*40], job, sealed if phase == "sealed" else None)
                rw = [x for x in cmd if x.startswith("--property=ReadWritePaths=")]
                self.assertEqual(rw, ["--property=ReadWritePaths="+str(job/phase)])
                self.assertIn("--property=BindReadOnlyPaths="+str(job/"prepare"), cmd)
                self.assertIn("--property=PrivateNetwork=yes", cmd)
                self.assertIn("--uid=sondaml-build", cmd)
                if phase == "sealed":
                    self.assertIn(f"--property=BindReadOnlyPaths={sealed}:{job / 'sealed-engine'}", cmd)

    def test_orphan_blocks_update_and_manual_rehearsal_before_allocation(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(coordinator, "ROOT", Path(tmp)), \
                patch.object(coordinator.System, "cleanup_work", return_value=True), \
                patch.object(coordinator, "import_binary") as copy:
            for fn in (lambda: coordinator.System().build("a"*40, "b"*40, Path(tmp)/"candidate"),
                       lambda: coordinator.System().rehearse("a"*40, Path(tmp)/"shadow")):
                with self.assertRaisesRegex(coordinator.UpdateError, "still running"):
                    fn()
            copy.assert_not_called()
            self.assertFalse((Path(tmp)/"candidate").exists())
            self.assertFalse((Path(tmp)/"shadow").exists())

    def test_orphan_unit_detected_after_job_directory_was_removed(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(coordinator, "WORK", Path(tmp)), \
                patch.object(coordinator.shutil, "disk_usage", return_value=coordinator.shutil._ntuple_diskusage(1024, 20, 1004)):
            def system(args, **kw):
                if args[0] == "findmnt":
                    return "tmpfs"
                self.assertIn("list-units", args)
                return "sondaml-model-job-update-old-compile.service loaded active running build\n"
            with patch.object(coordinator.subprocess, "check_output", side_effect=system):
                self.assertTrue(coordinator.System().cleanup_work())

    def test_bad_sealed_digest_never_runs_artifact(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(worker, "data_run") as call:
            p = Path(tmp) / "engine"
            p.write_bytes(b"changed")
            with self.assertRaisesRegex(worker.updater.UpdateError, "digest mismatch"):
                worker.verify_sealed(Path(tmp), Path(tmp), p, "b"*40, "0"*64)
            call.assert_not_called()

    def test_numeric_reference_disagrees_before_wire_smoke(self):
        with tempfile.TemporaryDirectory() as tmp:
            job = Path(tmp)
            (job/"adapter").mkdir()
            (job/"adapter/go.mod").write_text("fixture")
            sealed = job/"sealed"
            sealed.write_bytes(b"engine")
            def result(binary, req):
                if binary.name == "reference":
                    return [dict(lp_evaluated=req["RXLat"] < 45, snr_total_db=-10.)] * 9
                return [dict(records=[dict(upstream_revision="a"*40, lp_evaluated=False,
                                           snr_total_db=-9.)] * 9)]
            with patch.object(worker, "check_sources"), patch.object(worker.updater, "run", return_value="a"*40), \
                    patch.object(worker, "data_run", side_effect=result), patch.object(worker, "check_api") as api:
                with self.assertRaisesRegex(worker.updater.UpdateError, "numeric reference mismatch"):
                    worker.verify_sealed(job, job, sealed, "a"*40, worker.file_sha(sealed))
                api.assert_not_called()


if __name__ == "__main__":
    unittest.main()
