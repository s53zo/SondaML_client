from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import model_worker as worker


class WorkerTests(unittest.TestCase):
    def test_compare_graph(self):
        with tempfile.TemporaryDirectory() as name:
            repo = Path(name)
            def git(*args):
                return subprocess.check_output(["git", "-c", "user.email=t@example.invalid",
                                                "-c", "user.name=Test", *args],
                                               cwd=repo, text=True, stderr=subprocess.PIPE).strip()
            git("init", "-q")
            git("commit", "-qm", "root", "--allow-empty")
            root = git("rev-parse", "HEAD")
            git("commit", "-qm", "next", "--allow-empty")
            next_sha = git("rev-parse", "HEAD")
            git("checkout", "-q", "--detach", root)
            git("commit", "-qm", "side", "--allow-empty")
            side = git("rev-parse", "HEAD")
            worker.require_descendant(repo, root, next_sha)
            for active, target in [(next_sha, root), (next_sha, next_sha),
                                   (side, next_sha), ("0"*40, next_sha), ("main", next_sha)]:
                with self.subTest(active=active, target=target), self.assertRaises(worker.updater.UpdateError):
                    worker.require_descendant(repo, active, target)

    def test_tampered_prepared_source_refused_before_build(self):
        with tempfile.TemporaryDirectory() as name:
            work = Path(name)
            repo = work / "upstream"
            repo.mkdir()
            def git(*args):
                return subprocess.check_output(["git", "-c", "user.email=t@example.invalid",
                                                "-c", "user.name=Test", *args],
                                               cwd=repo, text=True, stderr=subprocess.PIPE).strip()
            git("init", "-q")
            source = repo / "go.mod"
            source.write_text("module sample\n")
            git("add", "go.mod")
            git("commit", "-qm", "reference")
            target = git("rev-parse", "HEAD")
            git("update-ref", "refs/heads/candidate", target)
            with patch.object(worker.updater, "build_engine") as build:
                source.write_text("module changed\n")
                with self.assertRaises(worker.updater.UpdateError):
                    worker.verify_candidate(work, target)
                git("checkout", "--", "go.mod")
                extra = repo / "internal" / "propprior" / "extra.go"
                extra.parent.mkdir(parents=True)
                extra.write_text("package propprior\n")
                with self.assertRaisesRegex(worker.updater.UpdateError, "extra source"):
                    worker.verify_candidate(work, target)
                build.assert_not_called()

    def test_equal_source_only_for_rehearsal(self):
        with patch.object(worker.updater, "fetch_source") as fetch, patch.object(worker.updater, "git"):
            with self.assertRaises(worker.updater.UpdateError):
                worker.prepare_source(Path("/unused"), "a"*40, "a"*40)
            with self.assertRaises(worker.updater.UpdateError):
                worker.prepare_source(Path("/unused"), "a"*40, "b"*40, rehearsal=True)
            fetch.assert_not_called()
            worker.prepare_source(Path("/unused"), "a"*40, "a"*40, rehearsal=True)
            fetch.assert_called_once()

    def test_mismatch_and_failed_fetch_do_not_build(self):
        with patch.object(worker.updater, "git", return_value="b"*40), \
                patch.object(worker.updater, "build_engine") as build:
            with self.assertRaises(worker.updater.UpdateError):
                worker.verify_candidate(Path("/unused"), "a"*40)
            build.assert_not_called()
        with patch.object(worker.updater, "fetch_source", side_effect=worker.updater.UpdateError("offline")), \
                patch.object(worker.updater, "git") as git:
            with self.assertRaises(worker.updater.UpdateError):
                worker.prepare_source(Path("/unused"), "a"*40, "b"*40)
            git.assert_not_called()

    def test_manifest_failure_and_privileged_worker(self):
        with patch.object(worker.os, "geteuid", return_value=1000), \
                patch.object(worker.updater, "remote_revision", side_effect=worker.updater.UpdateError("offline")):
            with self.assertRaises(worker.updater.UpdateError):
                worker.main(["manifest"])
        with patch.object(worker.os, "geteuid", return_value=0), patch.object(worker.updater, "remote_revision") as fetch:
            with self.assertRaises(worker.updater.UpdateError):
                worker.main(["manifest"])
            fetch.assert_not_called()

    def test_nonempty_and_relative_workspace_rejected(self):
        with tempfile.TemporaryDirectory() as name, self.assertRaises(worker.updater.UpdateError):
            (Path(name) / "existing").touch()
            worker.work_environment(name, prepare=True)
        with self.assertRaises(worker.updater.UpdateError):
            worker.work_environment(".", prepare=True)


if __name__ == "__main__":
    unittest.main()
