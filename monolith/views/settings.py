"""Settings: app-wide tabs (Theme, Logging) around the tab each package offers."""

import logging

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from shared import logging_setup
from shared.plugin import Plugin

log = logging.getLogger("goblin.settings")


class ThemeTab(QWidget):
    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        form = QFormLayout()
        theme = QComboBox()
        theme.addItems(["System", "Light", "Dark"])
        form.addRow("Theme:", theme)
        font = QComboBox()
        font.addItems(["Default", "Monospace", "Serif"])
        form.addRow("Font:", font)
        layout.addLayout(form)
        layout.addStretch()


class LoggingTab(QWidget):
    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)

        self.enable = QCheckBox("Write logs to a file")
        self.enable.setChecked(logging_setup.is_enabled())
        self.enable.toggled.connect(logging_setup.set_enabled)
        layout.addWidget(self.enable)

        form = QFormLayout()
        self.level = QComboBox()
        self.level.addItems(logging_setup.LOG_LEVELS)
        self.level.setCurrentText(logging_setup.get_level())
        self.level.currentTextChanged.connect(logging_setup.set_log_level)
        form.addRow("Level (whole application):", self.level)
        layout.addLayout(form)

        path_row = QHBoxLayout()
        path_row.addWidget(QLabel(f"Folder: {logging_setup.LOG_DIR}"))
        open_btn = QPushButton("Open Folder")
        open_btn.clicked.connect(self._open_folder)
        path_row.addWidget(open_btn)
        clear_btn = QPushButton("Clear Logs")
        clear_btn.clicked.connect(self._clear_logs)
        path_row.addWidget(clear_btn)
        path_row.addStretch()
        layout.addLayout(path_row)

        note = QLabel("The log file rotates at 1 MB; the three most recent files are kept.")
        note.setEnabled(False)
        layout.addWidget(note)
        layout.addStretch()

    def _clear_logs(self):
        answer = QMessageBox.question(
            self, "Clear logs", f"Permanently clear all logs in {logging_setup.LOG_DIR}?",
            defaultButton=QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        cleared, skipped = logging_setup.clear_logs()
        text = f"Cleared {cleared} file(s)."
        if skipped:
            text += f" {skipped} file(s) are in use and were left."
        QMessageBox.information(self, "Clear logs", text)

    def _open_folder(self):
        logging_setup.LOG_DIR.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(logging_setup.LOG_DIR)))


class Settings(QWidget):
    def __init__(self, plugins: list[Plugin]):
        super().__init__()
        layout = QVBoxLayout(self)
        tabs = QTabWidget()
        tabs.addTab(ThemeTab(), "Theme")
        for plugin in plugins:
            if plugin.settings is None:
                continue
            try:
                tabs.addTab(plugin.settings(), plugin.label)
            except Exception:
                log.exception("Settings tab for %s failed", plugin.id)
        tabs.addTab(LoggingTab(), "Logging")
        layout.addWidget(tabs)
