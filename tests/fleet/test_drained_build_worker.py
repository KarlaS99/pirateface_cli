"""A drained build-only worker ends, as pf work does; a node with a budget goes on seeding. No network."""

import contextlib
import hashlib
import io
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pirateface import cli, config
from pirateface.fleet import account, builder, heartbeat, plan, runner
from pirateface.seed import command, user
from pirateface.work import checkpoint, drain, hf_file, site

MODEL = {"a": b"a" * 200_000, "b": b"b" * 200_000}
TURNS = 20  # Builder.wait calls before a worker that should have ended gets a Ctrl-C


class DrainedBuildWorker(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        self.waits = 0
        real_wait = builder.Builder.wait

        def wait(running, seconds, **kwargs):
            self.waits += 1
            if self.waits > TURNS:
                raise KeyboardInterrupt  # still running: the test sees pf end with 130
            return real_wait(running, seconds, **kwargs)

        for target, name, value in (
            (config, "CACHE_DIR", str(root / "cache")),
            (runner, "POLL_SECONDS", 0.05),
            (checkpoint, "STATE_FILE", root / "config" / "work-lease.json"),
            (user, "YES", True),
            (command, "run", Mock(return_value="another mode ran")),
            (site, "request", self.site),
            (hf_file, "Download", self.hugging_face),
            (hf_file, "ensure_public_repo", Mock()),
            (heartbeat, "send", Mock()),
            (heartbeat, "start", Mock()),
            (account, "start", Mock()),
            (account, "_get_session", Mock()),
            (builder.api, "trackers", lambda key: ["https://t.invalid/a"]),
            (builder.Builder, "wait", wait),
            (plan, "fetch", Mock(return_value=plan.Plan(1 << 30, 0, (), ()))),
        ):
            self.enterContext(patch.object(target, name, value))
        self.enterContext(patch.dict(os.environ, {"PIRATEFACE_KEY": "pfct_" + "0" * 32, "PF_NO_BLOCK_PROOFS": "1"}))
        self.jobs = ["org/model"]
        self.submitted = []
        self.on_fetch = lambda path: None

    def site(self, path, key, body, timeout=120):
        if path == "/api/work/complete":
            self.submitted.append(body["leaseId"])
            return 200, {"ok": True, "status": "approved"}
        if "leaseId" in body:
            return 200, {"ok": True}
        if not self.jobs:
            return 204, None
        repo = self.jobs.pop()
        files = [{"path": p, "size": len(d), "sha256": hashlib.sha256(d).hexdigest()} for p, d in MODEL.items()]
        return 200, {"repoId": repo, "revision": "abc123", "leaseId": f"lease of {repo}", "files": files}

    def hugging_face(self, url, headers, path, offset, size, connections):
        self.on_fetch(path)
        return (chunk for chunk in [MODEL[path][offset:]])

    def drain_while_building(self, name):
        def fetch(path):
            if path == "a":
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(drain.request(name), 0)

        self.on_fetch = fetch

    def pf(self, *argv):
        """How pf ended (0 or None for a normal end, 130 after the guard's Ctrl-C) and what it printed."""
        out = io.StringIO()
        with patch("sys.argv", ["pf", *argv]), contextlib.redirect_stdout(out):
            try:
                end = cli.main()
            except SystemExit as e:
                end = e.code
        return end, out.getvalue()

    def test_a_drained_build_only_worker_finishes_its_job_and_ends(self):
        self.drain_while_building("w")

        def sleep(seconds):
            if seconds > 60:
                raise AssertionError(f"slept out the plan interval ({seconds:.0f} s) instead of ending")
            time.sleep(seconds)

        with (
            patch.object(runner, "POLL_SECONDS", 3600),
            patch.object(builder, "time", SimpleNamespace(monotonic=time.monotonic, sleep=sleep)),
        ):
            end, out = self.pf("seed", "--build", "--name", "w")
        self.assertFalse(end, out)  # a normal end, so a supervisor's Restart=on-failure leaves it stopped
        self.assertEqual(self.submitted, ["lease of org/model"])  # the job in flight is finished first
        self.assertIn("Drained. No new job will be claimed.", out)
        self.assertIn("drained, and nothing is held here to seed: stopping", out)
        self.assertLess(self.waits, TURNS)

    def test_a_build_only_worker_that_is_not_drained_goes_on(self):
        end, out = self.pf("seed", "--build", "--name", "w")
        self.assertEqual(end, 130, out)  # only the guard's Ctrl-C ended it
        self.assertEqual(self.submitted, ["lease of org/model"])
        self.assertNotIn("Drained", out)

    def test_a_drained_node_with_a_budget_goes_on_seeding(self):
        self.drain_while_building("w")
        end, out = self.pf("seed", "--budget", "1G", "--build", "--name", "w")
        self.assertEqual(end, 130, out)
        self.assertEqual(self.submitted, ["lease of org/model"])
        self.assertIn("Drained. No new job will be claimed.", out)
        self.assertNotIn("stopping", out)


class DrainedWithNothingToSeed(unittest.TestCase):
    def test_a_worker_that_still_holds_files_goes_on_seeding_them(self):
        drained, held = SimpleNamespace(drained=True), SimpleNamespace(entries=[object()])
        self.assertFalse(runner._drained_with_nothing_to_seed(drained, held))

    def test_only_a_drained_worker_that_holds_nothing_ends(self):
        empty = SimpleNamespace(entries=[])
        self.assertTrue(runner._drained_with_nothing_to_seed(SimpleNamespace(drained=True), empty))
        self.assertFalse(runner._drained_with_nothing_to_seed(SimpleNamespace(drained=False), empty))


if __name__ == "__main__":
    unittest.main()
