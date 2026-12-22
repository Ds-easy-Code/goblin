import logging
import os
from pathlib import Path

from PySide6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTextEdit,
)
from PySide6.QtCore import QFileSystemWatcher, QDateTime

from shared import config

log = logging.getLogger("goblin.watchdog")


class Page(QWidget):
    def __init__(self):
        super().__init__()
        self.watching = False
        layout = QVBoxLayout(self)

        controls = QHBoxLayout()
        self.start_btn = QPushButton("Start")
        self.stop_btn = QPushButton("Stop")
        self.stop_btn.setEnabled(False)
        self.status_label = QLabel("Stopped")
        self.start_btn.clicked.connect(self._start)
        self.stop_btn.clicked.connect(self._stop)
        controls.addWidget(self.start_btn)
        controls.addWidget(self.stop_btn)
        controls.addWidget(self.status_label)
        controls.addStretch()
        layout.addLayout(controls)

        layout.addWidget(QLabel("Changes"))
        self.log = QTextEdit()
        self.log.setReadOnly(True)
        layout.addWidget(self.log, 1)

        self.watcher = QFileSystemWatcher()
        self.watcher.directoryChanged.connect(self._on_dir_changed)
        self.watcher.fileChanged.connect(self._on_file_changed)

    def _start(self):
        folders = [p for p in config.get("GOBLIN_WATCHDOG_FOLDERS").split(os.pathsep) if p]
        if not folders:
            self._append_log("No folders configured. Add folders in Settings > Watchdog.")
            return
        added = 0
        for path in folders:
            if Path(path).exists() and self.watcher.addPath(path):
                added += 1
            else:
                self._append_log(f"Skipped missing or unwatched path: {path}")
        if added == 0:
            self._append_log("No valid folders could be watched.")
            return
        self.watching = True
        self.start_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.status_label.setText(f"Watching {added} folder{'s' if added != 1 else ''}")
        self._append_log(f"Started watching {added} folder{'s' if added != 1 else ''}")

    def _stop(self):
        paths = self.watcher.directories() + self.watcher.files()
        if paths:
            self.watcher.removePaths(paths)
        self.watching = False
        self.start_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)
        self.status_label.setText("Stopped")
        self._append_log("Stopped")

    def _on_dir_changed(self, path: str):
        self._append_log(f"Directory changed: {path}")

    def _on_file_changed(self, path: str):
        self._append_log(f"File changed: {path}")

    def _append_log(self, message: str):
        timestamp = QDateTime.currentDateTime().toString("hh:mm:ss")
        self.log.append(f"[{timestamp}] {message}")
        log.info(message)
