"""Work progress when the output is a log (a systemd unit, a tmux pipe to tee), not a terminal. No network."""

import contextlib
import io
import unittest
from unittest.mock import patch

from pirateface import ui


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class WorkProgressInALog(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.enterContext(patch("time.monotonic", self.clock))
        self.enterContext(patch.object(ui, "QUIET", False))
        self.enterContext(patch.object(ui.sys.stderr, "isatty", return_value=False))
        self.out = io.StringIO()
        self.enterContext(contextlib.redirect_stdout(self.out))

    def lines(self):
        return self.out.getvalue().splitlines()

    def test_a_long_job_prints_a_progress_line_every_few_minutes(self):
        progress = ui.work_progress(1_000_000_000_000)
        self.clock.now += ui.WORK_LOG_EVERY - 1
        progress.update(100_000_000)
        self.assertEqual(self.lines(), [])  # not yet
        self.clock.now += 1
        progress.update(200_000_000)
        self.clock.now += ui.WORK_LOG_EVERY
        progress.update(300_000_000)
        progress.close()
        self.assertEqual(
            self.lines(),
            [
                "    progress  0.30 GB of 1000.00 GB (0.0%), 1.0 MB/s",
                "    progress  0.60 GB of 1000.00 GB (0.1%), 1.0 MB/s",
            ],
        )

    def test_saved_bytes_count_toward_done_but_not_the_rate(self):
        progress = ui.work_progress(10_000_000_000)
        ui.work_reuse(progress, 6_000_000_000)
        self.clock.now += ui.WORK_LOG_EVERY
        progress.update(30_000_000)
        self.assertEqual(self.lines(), ["    progress  6.03 GB of 10.00 GB (60.3%), 0.1 MB/s"])

    def test_a_stalled_job_prints_nothing(self):
        progress = ui.work_progress(10_000_000_000)
        progress.update(1)
        self.clock.now += 10 * ui.WORK_LOG_EVERY
        self.assertEqual(self.lines(), [])  # no bytes, no line: the silence is the stall

    def test_an_empty_job_has_no_percentage(self):
        progress = ui.work_progress(0)
        self.clock.now += ui.WORK_LOG_EVERY
        progress.update(0)
        self.assertEqual(self.lines(), ["    progress  0.00 GB of 0.00 GB, 0.0 kB/s"])

    def test_pf_quiet_prints_nothing(self):
        with patch.object(ui, "QUIET", True):
            progress = ui.work_progress(10_000_000_000)
        self.clock.now += ui.WORK_LOG_EVERY
        progress.update(5_000_000_000)
        progress.close()
        self.assertEqual(self.lines(), [])

    def test_a_terminal_still_gets_the_bar_and_no_lines(self):
        terminal = io.StringIO()
        terminal.isatty = lambda: True
        with contextlib.redirect_stderr(terminal):
            progress = ui.work_progress(10_000_000_000)
            self.assertFalse(progress.disable)
            self.clock.now += ui.WORK_LOG_EVERY
            progress.update(5_000_000_000)
            ui.work_reuse(progress, 1_000_000_000)
            self.assertEqual(progress.n, 6_000_000_000)
            progress.close()
        self.assertEqual(self.lines(), [])


if __name__ == "__main__":
    unittest.main()
