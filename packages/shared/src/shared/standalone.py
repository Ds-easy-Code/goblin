"""Run one package on its own: a window with its page and (if it has one) its Settings tab."""

from __future__ import annotations

import logging
import multiprocessing
import sys

from PySide6.QtWidgets import QApplication, QMainWindow, QTabWidget

from shared import jobs, logging_setup
from shared.plugin import Plugin

log = logging.getLogger("goblin.app")


def run(plugin: Plugin) -> int:
    multiprocessing.freeze_support()
    logging_setup.set_app(plugin.id)
    logging_setup.capture_console()  # before Qt loads, so nothing reaches the terminal
    logging_setup.setup_logging()
    sys.excepthook = lambda t, e, tb: log.critical("Unhandled exception", exc_info=(t, e, tb))
    log.info("Starting %s on its own", plugin.label)
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    jobs.manager().register(*plugin.jobs)
    win = QMainWindow()
    win.setWindowTitle(f"Goblin - {plugin.label}")
    win.resize(1000, 650)
    page = plugin.page()
    if plugin.settings:
        tabs = QTabWidget()
        tabs.addTab(page, plugin.label)
        tabs.addTab(plugin.settings(), "Settings")
        win.setCentralWidget(tabs)
    else:
        win.setCentralWidget(page)
    win.show()
    return app.exec()
