"""Exercise selection and promotion with real shallow Git history and no network."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import model_gate as gate


def manifest(path, sha):
    (path / "tested-model.json").write_text(json.dumps({"upstream_revision": sha}))


class ModelGateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.upstream = self.root / "upstream-source"
        self.trusted = self.root / "trusted"
        self.proposed = self.root / "pr"
        for path in (self.upstream, self.trusted, self.proposed):
            path.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "uploadpack.allowFilter", "true")
        files = ("go.mod", "go.sum", "spot/bands.go", "internal/propprior/model.go",
                 "internal/solarpath/doc.go", "internal/logutil/doc.go", "data/config/path_reliability.yaml")
        for filename in files:
            path = self.upstream / filename
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture\n")
        self.initial = self.commit("First model")
        (self.upstream / "README.md").write_text("non-model change\n")
        self.doc = self.commit("Edit docs")
        (self.upstream / "internal/propprior/model.go").write_text("new model\n")
        self.next = self.commit("New model")
        self.git("switch", "-q", "-c", "side", self.initial)
        (self.upstream / "internal/propprior/model.go").write_text("other model\n")
        self.side = self.commit("Divergent model")
        self.git("switch", "-q", "main")
        manifest(self.trusted, self.initial)
        manifest(self.proposed, self.initial)
        for obj, attr, value in ((gate, "ROOT", self.trusted), (gate.updater, "UPSTREAM", self.upstream.as_uri())):
            change = patch.object(obj, attr, value)
            change.start()
            self.addCleanup(change.stop)

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=t@example.invalid",
                                        *args], cwd=self.upstream, text=True, stderr=subprocess.PIPE).strip()

    def commit(self, title):
        self.git("add", ".")
        self.git("commit", "-qm", title)
        return self.git("rev-parse", "HEAD")

    def selection(self, event, ref):
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            return gate.prepare(Path(tmp) / "fetched", self.proposed, event, ref)

    def test_pr_verifies_unchanged_pin_and_changed_model_without_promotion(self):
        (self.proposed / "engine").mkdir()
        (self.proposed / "engine/api.go").write_text("changed adapter")
        self.assertEqual(self.selection("pull_request", "refs/pull/42/merge"), (self.initial, False, True))
        manifest(self.proposed, self.next)
        self.assertEqual(self.selection("pull_request", "refs/pull/42/merge"), (self.next, False, True))
        for event, ref in [("pull_request", "refs/heads/main"), ("pull_request_target", "refs/heads/main"),
                           ("workflow_dispatch", "refs/heads/feature"), ("push", "refs/heads/main")]:
            with self.subTest(event=event, ref=ref), self.assertRaises(gate.updater.UpdateError):
                gate.promote(self.next, event, ref)
        self.assertEqual(gate.pinned_revision(self.trusted), self.initial)

    def test_scheduled_unchanged_skips_but_manual_and_push_still_verify(self):
        for path in (self.trusted, self.proposed):
            manifest(path, self.next)
        self.assertEqual(self.selection("schedule", "refs/heads/main"), (self.next, False, False))
        self.assertEqual(self.selection("workflow_dispatch", "refs/heads/main"), (self.next, False, True))
        self.assertEqual(self.selection("push", "refs/heads/main"), (self.next, False, True))

    def test_new_descendant_promotes_only_model_changes(self):
        self.assertEqual(self.selection("schedule", "refs/heads/main"), (self.next, True, True))
        with self.assertRaisesRegex(gate.updater.UpdateError, "No verified"):
            gate.promote(self.doc, "schedule", "refs/heads/main")
        gate.promote(self.next, "workflow_dispatch", "refs/heads/main")
        self.assertEqual(gate.pinned_revision(self.trusted), self.next)

    def test_reverse_and_divergent_revisions_fail_before_publication(self):
        manifest(self.trusted, self.next)
        for sha in (self.initial, self.side):
            manifest(self.proposed, sha)
            with self.subTest(sha=sha):
                with self.assertRaisesRegex(gate.updater.UpdateError, "descendant"):
                    self.selection("pull_request", "refs/pull/1/merge")
                with self.assertRaisesRegex(gate.updater.UpdateError, "descendant"):
                    gate.promote(sha, "schedule", "refs/heads/main")
                self.assertEqual(gate.pinned_revision(self.trusted), self.next)

    def test_pr_pin_must_be_a_small_regular_manifest(self):
        path = self.proposed / "tested-model.json"
        path.unlink()
        path.symlink_to(self.trusted / "tested-model.json")
        with self.assertRaisesRegex(gate.updater.UpdateError, "regular"):
            self.selection("pull_request", "refs/pull/1/merge")
        path.unlink()
        path.write_text("x" * 4097)
        with self.assertRaisesRegex(gate.updater.UpdateError, "4096"):
            self.selection("pull_request", "refs/pull/1/merge")


if __name__ == "__main__":
    unittest.main()
