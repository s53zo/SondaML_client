"""Filesystem recovery and operational gate tests; the system manager is simulated."""

from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import model_install as m


class LostPower(BaseException):
    pass


class InstallFixtures(unittest.TestCase):
    def setUp(self):
        stack = (
            self.enterContext(ExitStack())
            if hasattr(self, "enterContext")
            else ExitStack()
        )
        self.addCleanup(stack.close)
        self.stack = stack
        self.temp = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.top = self.temp / "root"
        self.units = self.temp / "units"
        self.src = self.temp / "src"
        self.top.mkdir(mode=0o755)
        self.units.mkdir(mode=0o755)
        self.src.mkdir(mode=0o755)
        shutil.copytree(
            m.SRC / "deploy",
            self.src / "deploy",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        for directory in ("client", "engine", "ci"):
            (self.src / directory).mkdir()
        for name in ("api_archive.py", "archive_weather.py"):
            (self.src / "client" / name).write_text("# pinned source\n")
        (self.src / "engine/main.go").write_text("package main\n")
        (self.src / "tested-model.json").write_text("{}")
        self.git("init", "-q")
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")
        self.adapter = self.git("rev-parse", "HEAD")
        self.release = hashlib.sha256(b"running binary").hexdigest()
        self.active = self.top / "releases" / self.release
        self.active.mkdir(parents=True)
        (self.active / "sondaml-engine").write_bytes(b"running binary")
        shutil.copytree(self.src / "client", self.active / "client")
        (self.top / "current").symlink_to(self.active)
        self.identity = None
        self.commands = []
        self.verify_count = 0
        stack.enter_context(patch.object(m, "canonical_active", return_value="123"))
        stack.enter_context(patch.object(m, "assert_idle", side_effect=self.idle))
        stack.enter_context(patch.object(m, "verify_units", side_effect=self.verify))
        stack.enter_context(
            patch.object(m, "account", side_effect=lambda: self.identity)
        )
        stack.enter_context(patch.object(m, "run", side_effect=self.command))
        stack.enter_context(
            patch.object(m, "prepare_toolchain", side_effect=self.compiler)
        )

    def git(self, *args):
        return subprocess.check_output(
            [
                "git",
                "-C",
                self.src,
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.invalid",
                *args,
            ],
            text=True,
        ).strip()

    def idle(self, root, *, resume_enable=False):
        m.require(
            not (root / "model-update-transaction.json").exists(), "pending release"
        )

    def compiler(self, stage):
        (stage / "go/bin").mkdir(parents=True)
        (stage / "go/bin/go").write_text("test compiler")
        return m.fingerprint(m.tree_hashes(stage / "go", snapshot=False))

    def command(self, args, **kwargs):
        self.commands.append(args)
        if args[0] == "useradd":
            self.identity = args[args.index("--comment") + 1]

    def verify(self, stage, units):
        self.verify_count += 1
        self.assertIn(
            "|| exec ", (stage / "units/sondaml-api-model-recover.service").read_text()
        )
        self.assertTrue((stage / "units" / m.DROP).is_file())

    def install(self):
        m.provision(self.top, self.units, self.src, self.adapter, self.release)

    def test_strict_umask_readable_and_repeated_install_is_noop(self):
        mask = os.umask(0o077)
        try:
            self.install()
        finally:
            os.umask(mask)
        for f in (self.top / "updater").rglob("*"):
            self.assertEqual(f.stat().st_mode & 0o777, 0o755 if f.is_dir() else 0o644)
        self.assertEqual((self.top / "updater").stat().st_mode & 0o777, 0o755)
        state = (self.top / "model-install-state.json").read_bytes()
        count = len(self.commands)
        self.install()
        self.assertEqual((self.top / "model-install-state.json").read_bytes(), state)
        self.assertEqual(len(self.commands), count)
        (self.top / "updater/deploy/model_worker.py").chmod(0o600)
        with self.assertRaisesRegex(m.InstallError, "mode"):
            self.install()

    def test_journal_and_unknown_existing_asset_preserved(self):
        (self.top / "model-update-transaction.json").write_text("in progress")
        with self.assertRaises(m.InstallError):
            self.install()
        self.assertFalse((self.top / "updater").exists())
        (self.top / "model-update-transaction.json").unlink()
        foreign = self.units / "sondaml-api-model-update.service"
        foreign.write_text("someone else's service")
        with self.assertRaisesRegex(m.InstallError, "unmanaged"):
            self.install()
        self.assertEqual(foreign.read_text(), "someone else's service")
        self.assertIsNone(self.identity)

    def test_recover_after_compiler_snapshot_each_unit_and_daemon_failure(self):
        original = m.reconcile
        for position in ["tools", "snapshot", *m.UNIT_SOURCES, "reload"]:
            with self.subTest(position=position):
                root = self.temp / ("case-" + str(self.verify_count))
                shutil.copytree(self.top, root, symlinks=True)
                units = root / "units"
                units.mkdir()
                self.identity = None

                def checkpoint(step):
                    if step == position:
                        raise LostPower

                def stage(r, u, s, rec, **kw):
                    checkpoint("tools")
                    return original(r, u, s, rec, after=checkpoint)

                def command(args, **kw):
                    if args == ["systemctl", "daemon-reload"]:
                        checkpoint("reload")
                    return self.command(args, **kw)

                with patch.object(m, "reconcile", side_effect=stage), patch.object(
                    m, "run", side_effect=command
                ):
                    with self.assertRaises(LostPower):
                        m.provision(root, units, self.src, self.adapter, self.release)
                self.assertTrue((root / "model-install-pending.json").is_file())
                m.provision(root, units, self.src, self.adapter, self.release)
                self.assertFalse((root / "model-install-pending.json").exists())
                self.assertEqual(
                    m.inventory(root, units),
                    m.read(root / "model-install-state.json")["desired"],
                )

    def test_interrupted_managed_upgrade_preserves_prior_snapshot_and_backup(self):
        self.install()
        before = m.inventory(self.top, self.units)
        original = (self.top / "updater/deploy/model_worker.py").read_bytes()
        (self.src / "deploy/model_worker.py").write_bytes(
            original + b"\n# reviewed upgrade\n"
        )
        target = self.src / "deploy/sondaml-api-model-update.service"
        target.write_bytes(target.read_bytes() + b"\n# fixture upgrade\n")
        run = m.reconcile

        def stop(*args, **kw):
            def checkpoint(step):
                if step == "snapshot":
                    raise LostPower

            run(*args, after=checkpoint)

        with patch.object(m, "reconcile", side_effect=stop), self.assertRaises(
            LostPower
        ):
            self.install()
        backup = self.top / "model-install-previous"
        self.assertEqual(m.inventory(backup, backup / "units"), before)
        self.assertEqual(
            (backup / "updater/deploy/model_worker.py").read_bytes(), original
        )
        self.install()
        self.assertEqual(
            (self.top / "updater/deploy/model_worker.py").read_bytes(),
            original + b"\n# reviewed upgrade\n",
        )
        self.assertEqual(m.inventory(backup, backup / "units"), before)

    def test_only_recorded_stale_scratch_is_cleaned(self):
        owned = ".updater-setup-" + ("a" * 32)
        other = self.top / ".updater-setup-unrelated"
        other.mkdir()
        (self.top / owned).mkdir()
        (self.top / owned / "partial").write_bytes(b"incomplete")
        m.save(self.top / "model-install-work.json", {"directory": owned})
        with m.install_workspace(self.top) as new:
            self.assertTrue(new.is_dir())
            self.assertFalse((self.top / owned).exists())
        self.assertTrue(other.is_dir())

    def test_interrupted_rehearsal_cleans_only_recorded_root_disk_scratch(self):
        stale = self.top / (".model-rehearsal-" + "b" * 32)
        stale.mkdir()
        (stale / "sondaml-engine").write_bytes(b"partial candidate")
        other = self.top / ".model-rehearsal-foreign"
        other.mkdir()
        marker = self.top / "model-rehearsal-work.json"
        m.save(marker, {"directory": stale.name})
        with m.install_workspace(self.top, rehearsal=True) as staged:
            self.assertTrue(staged.is_dir())
            self.assertFalse(stale.exists())
            self.assertTrue(other.is_dir())
        self.assertFalse(marker.exists())
        m.save(marker, {"directory": other.name})
        with self.assertRaises(m.InstallError), m.install_workspace(
            self.top, rehearsal=True
        ):
            pass
        self.assertTrue(other.is_dir())

    def test_enable_recovers_between_enable_and_start_and_revalidates(self):
        self.install()
        m.save(
            self.top / "model-rehearsal-ok.json",
            dict(
                generation=m.generation(self.top, self.units),
                release=self.release,
                sealed_sha256="b" * 64,
                revision="a" * 40,
            ),
        )
        states = {"enabled": False, "fail": True}

        def idle(root, *, resume_enable=False):
            if states["enabled"] and not resume_enable:
                raise m.InstallError("timer enabled")

        def command(args):
            if args[1] == "enable":
                states["enabled"] = True
            if args[1] == "start" and states["fail"]:
                states["fail"] = False
                raise LostPower

        with patch.object(m, "assert_idle", side_effect=idle), patch.object(
            m, "run", side_effect=command
        ):
            with self.assertRaises(LostPower):
                m.enable(self.top, self.units)
            self.assertTrue(states["enabled"])
            m.enable(self.top, self.units)
            (self.top / "model-rehearsal-ok.json").unlink()
            with self.assertRaises(FileNotFoundError):
                m.enable(self.top, self.units)

    def test_unknown_drift_during_resume_stays_untouched(self):
        old = m.reconcile

        def stop(*args, **kw):
            def check(point):
                if point == "snapshot":
                    raise LostPower

            old(*args, after=check)

        with patch.object(m, "reconcile", side_effect=stop), self.assertRaises(
            LostPower
        ):
            self.install()
        unrelated = self.units / m.TIMER
        unrelated.write_text("administrator change")
        with self.assertRaisesRegex(m.InstallError, "Unmanaged"):
            self.install()
        self.assertEqual(unrelated.read_text(), "administrator change")

    def test_incomplete_receipt_cannot_arm_timer(self):
        self.install()
        m.save(
            self.top / "model-rehearsal-ok.json",
            {"generation": m.generation(self.top, self.units)},
        )
        with self.assertRaisesRegex(m.InstallError, "Incomplete"):
            m.enable(self.top, self.units)
        self.assertNotIn(["systemctl", "enable", m.TIMER], self.commands)

    def test_gates_depend_on_successful_current_generation(self):
        self.install()
        with self.assertRaises((m.InstallError, FileNotFoundError)):
            m.enable(self.top, self.units)
        gen = m.generation(self.top, self.units, verify_compiler=True)
        m.save(
            self.top / "model-rehearsal-ok.json",
            dict(
                generation=gen,
                release=self.release,
                sealed_sha256="b" * 64,
                revision="a" * 40,
            ),
        )
        m.enable(self.top, self.units)
        self.assertEqual(
            self.commands[-2:],
            [["systemctl", "enable", m.TIMER], ["systemctl", "start", m.TIMER]],
        )
        (self.units / m.DROP).write_text("other unit")
        with self.assertRaisesRegex(m.InstallError, "changed"):
            m.enable(self.top, self.units)


if __name__ == "__main__":
    unittest.main()
