"""goblin                 desktop app with every installed package
goblin web [...]       local dashboard          (same as: automation web)
goblin <command> ...   pipeline CLI             (same as: automation <command>)
"""

import logging
import multiprocessing
import sys

log = logging.getLogger("goblin.app")


def main() -> int:
    multiprocessing.freeze_support()
    if len(sys.argv) > 1:  # web, import-bluerock and the pipeline commands belong to the automation package
        from automation.__main__ import main as automation

        return automation()

    from shared import logging_setup

    logging_setup.capture_console()  # before Qt loads, so nothing reaches the terminal
    logging_setup.setup_logging()
    log.info("Starting Goblin")

    from PySide6.QtWidgets import QApplication

    from monolith.loader import load_plugins
    from monolith.scheduler import Scheduler
    from monolith.views.layout import MainWindow
    from shared import jobs

    app = QApplication([])
    loaded = load_plugins()
    manager = jobs.manager()
    for plugin in loaded.plugins:
        manager.register(*plugin.jobs)
    window = MainWindow(loaded, manager, Scheduler(manager))
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
