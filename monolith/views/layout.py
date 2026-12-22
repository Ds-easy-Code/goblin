"""The main window: a navigation list beside a stack of pages, each built when first opened."""

import logging
from collections.abc import Callable
from dataclasses import dataclass

from PySide6.QtWidgets import (
    QApplication,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QSplitter,
    QStackedWidget,
    QWidget,
)

from monolith.loader import Loaded
from monolith.scheduler import Scheduler
from monolith.views.home import Home
from monolith.views.job_monitor import JobMonitor
from monolith.views.settings import Settings
from shared.jobs import JobManager

log = logging.getLogger("goblin.app")


@dataclass
class Entry:
    label: str
    icon: str
    build: Callable[[], QWidget]


class MainWindow(QMainWindow):
    def __init__(self, loaded: Loaded, manager: JobManager, scheduler: Scheduler):
        super().__init__()
        self.setWindowTitle("Goblin")
        self.resize(1000, 650)

        self.entries = [Entry("Home", "SP_DirHomeIcon", lambda: Home(loaded))]
        self.entries += [Entry(p.label, p.icon, p.page) for p in loaded.plugins]
        if manager.jobs():
            self.entries.append(Entry("Jobs", "SP_FileDialogDetailedView", lambda: JobMonitor(manager, scheduler)))
        self.entries.append(Entry("Settings", "SP_FileDialogContentsView", lambda: Settings(loaded.plugins)))
        self.built = [False] * len(self.entries)

        splitter = QSplitter()
        self.setCentralWidget(splitter)
        self.nav = QListWidget()
        self.nav.setFixedWidth(180)
        self.stack = QStackedWidget()
        splitter.addWidget(self.nav)
        splitter.addWidget(self.stack)

        style = QApplication.style()
        for entry in self.entries:
            item = QListWidgetItem(entry.label)
            if entry.icon:
                item.setIcon(style.standardIcon(getattr(style.StandardPixmap, entry.icon)))
            self.nav.addItem(item)
            self.stack.addWidget(QWidget())  # placeholder until the page is first opened

        self.nav.currentRowChanged.connect(self.show_page)
        self.nav.setCurrentRow(0)

    def show_page(self, row: int) -> None:
        if row < 0:
            return
        if not self.built[row]:
            entry = self.entries[row]
            log.debug("Opening page %s", entry.label)
            try:
                widget = entry.build()
            except Exception as exc:
                log.exception("Page %s failed to open", entry.label)
                widget = QLabel(f"Could not open {entry.label}:\n{exc}")
            placeholder = self.stack.widget(row)
            self.stack.removeWidget(placeholder)
            placeholder.deleteLater()
            self.stack.insertWidget(row, widget)
            self.built[row] = True
        self.stack.setCurrentIndex(row)
