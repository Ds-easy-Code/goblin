import os
import threading
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from shared import paths
from shared.jobs import JobManager
from shared.plugin import Job, JobContext

app = QApplication.instance() or QApplication([])


def wait(cond, seconds=10):
    end = time.time() + seconds
    while not cond() and time.time() < end:
        app.processEvents()
        time.sleep(0.01)
    return cond()


class JobsTest(unittest.TestCase):
    def setUp(self):
        self.mgr = JobManager()
        self.gate = threading.Event()

    def tearDown(self):
        self.gate.set()
        self.mgr.shutdown()

    def test_run_reports_state_message_and_progress(self):
        def work(ctx):
            ctx.progress_from(lambda: (3, 10))
            ctx.status("working")
            return "all done"

        self.mgr.register(Job("t.ok", "OK", work))
        run = self.mgr.start("t.ok")
        self.assertTrue(wait(lambda: not run.active))
        self.assertEqual((run.state, run.message, run.done, run.total), ("done", "all done", 3, 10))

    def test_failure_is_captured(self):
        def boom(ctx):
            raise RuntimeError("nope")

        self.mgr.register(Job("t.bad", "Bad", boom))
        run = self.mgr.start("t.bad")
        self.assertTrue(wait(lambda: not run.active))
        self.assertEqual((run.state, run.message), ("failed", "Error: nope"))

    def test_one_run_per_job_and_stop(self):
        def slow(ctx):
            seen = threading.Event()
            ctx.on_cancel(seen.set)
            seen.wait(10)
            return "stopped early"

        self.mgr.register(Job("t.slow", "Slow", slow))
        run = self.mgr.start("t.slow")
        self.assertIsNone(self.mgr.start("t.slow"))  # already running
        self.assertIs(self.mgr.active("t.slow"), run)
        self.mgr.stop(run)
        self.assertTrue(wait(lambda: not run.active))
        self.assertEqual(run.state, "cancelled")
        self.assertIsNotNone(self.mgr.start("t.slow"))  # free again

    def test_unknown_job(self):
        self.assertIsNone(self.mgr.start("nope"))

    def test_cancel_hook_runs_even_if_stop_came_first(self):
        ctx, hits = JobContext(), []
        ctx.request_cancel()
        ctx.on_cancel(lambda: hits.append(1))
        self.assertEqual(hits, [1])


class PathsTest(unittest.TestCase):
    def test_layout(self):
        self.assertTrue((paths.ROOT / "pyproject.toml").is_file())
        self.assertEqual(paths.output_dir("player"), paths.ROOT / "data/outputs/player")
        self.assertEqual(paths.LOG_DIR, paths.ROOT / "data/logs")


if __name__ == "__main__":
    unittest.main()
