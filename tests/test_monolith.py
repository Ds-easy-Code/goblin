import os
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QLabel, QTabWidget

from monolith.loader import load_plugins
from monolith.scheduler import Scheduler, parse_schedule
from monolith.views.job_monitor import JobMonitor
from monolith.views.layout import MainWindow
from shared import jobs
from shared.plugin import Job, Plugin

app = QApplication.instance() or QApplication([])


class LoaderTest(unittest.TestCase):
    def test_finds_every_installed_package_in_order(self):
        loaded = load_plugins(set())
        self.assertEqual([p.id for p in loaded.plugins], ["player", "automation", "watcher"])
        self.assertEqual(loaded.failures, {})

    def test_filter_and_missing(self):
        loaded = load_plugins({"watcher", "ghost"})
        self.assertEqual([p.id for p in loaded.plugins], ["watcher"])
        self.assertEqual(loaded.failures, {"ghost": "not installed"})

    def test_broken_plugin_does_not_stop_the_rest(self):
        real = load_plugins(set()).plugins

        class Bad:
            name, value = "bad", "bad.module:plugin"

            def load(self):
                raise ImportError("boom")

        good = type("Good", (), {"name": "player", "value": "x:y", "load": lambda self: real[0]})()
        with mock.patch("monolith.loader.entry_points", return_value=[Bad(), good]):
            loaded = load_plugins(set())
        self.assertEqual([p.id for p in loaded.plugins], ["player"])
        self.assertIn("ImportError: boom", loaded.failures["bad"])


class SchedulerTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_schedule("a.b=60, c.d=5"), {"a.b": 60, "c.d": 5})
        self.assertEqual(parse_schedule("a.b=0,x,y=z,=3,ok=2"), {"ok": 2})
        self.assertEqual(parse_schedule(""), {})

    def test_fire_starts_once(self):
        mgr = jobs.JobManager()
        mgr.register(Job("t.j", "J", lambda ctx: ctx.cancel.wait(5)))
        sched = Scheduler(mgr, "t.j=1,unknown=1")
        self.assertEqual(len(sched._timers), 1)  # the unknown job is ignored
        self.assertTrue(sched.fire("t.j"))
        self.assertFalse(sched.fire("t.j"))  # still running: skipped
        mgr.shutdown()


class WindowTest(unittest.TestCase):
    def test_pages_are_built_lazily_and_errors_stay_inside_the_page(self):
        def bad_page():
            raise RuntimeError("broken page")

        loaded = load_plugins(set())
        loaded.plugins.append(Plugin("bad", "Bad", page=bad_page))
        mgr = jobs.JobManager()
        for p in loaded.plugins:
            mgr.register(*p.jobs)
        win = MainWindow(loaded, mgr, Scheduler(mgr, ""))
        labels = [e.label for e in win.entries]
        self.assertEqual(labels, ["Home", "Player", "Automation", "Watchdog", "Bad", "Jobs", "Settings"])
        self.assertEqual(win.built, [True] + [False] * 6)  # only Home exists so far
        win.nav.setCurrentRow(labels.index("Bad"))
        self.assertIsInstance(win.stack.currentWidget(), QLabel)
        self.assertIn("broken page", win.stack.currentWidget().text())
        win.nav.setCurrentRow(labels.index("Automation"))
        self.assertEqual(type(win.stack.currentWidget()).__module__, "automation.ui")
        win.nav.setCurrentRow(labels.index("Settings"))
        tabs = win.stack.currentWidget().findChild(QTabWidget)
        self.assertEqual([tabs.tabText(i) for i in range(tabs.count())],
                         ["Theme", "Player", "Automation", "Watchdog", "Logging"])
        win.nav.setCurrentRow(labels.index("Jobs"))
        monitor = win.stack.currentWidget()
        self.assertIsInstance(monitor, JobMonitor)
        mgr.shutdown()


if __name__ == "__main__":
    unittest.main()
