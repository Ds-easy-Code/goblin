import sys

from PySide6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QFormLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QFileDialog,
)

from shared import config
from shared.shortcuts import ShortcutsBox

# Windows' native file dialog can fail or hang (COM); Qt's own dialog doesn't use COM.
DIALOG_OPTS = QFileDialog.Option.DontUseNativeDialog if sys.platform == "win32" else QFileDialog.Option(0)
FOLDERS = (
    ("PLAYER_DEFAULT_OPEN_DIR", "Default open folder:"),
    ("PLAYER_DEFAULT_SAVE_DIR", "Default save folder:"),
    ("PLAYER_DEFAULT_MOVE_DIR", "Default move folder:"),
    ("PLAYER_DEFAULT_DELETE_DIR", "Delete folder:"),
)


class PlayerTab(QWidget):
    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        form = QFormLayout()

        for key, label in FOLDERS:
            edit = QLineEdit(config.get(key))
            edit.setPlaceholderText("Not set in .env")
            edit.editingFinished.connect(lambda k=key, e=edit: self._save_folder(k, e))
            browse = QPushButton("Browse…")
            browse.clicked.connect(lambda _=False, k=key, e=edit: self._browse(k, e))
            clear = QPushButton("Clear")
            clear.clicked.connect(lambda _=False, k=key, e=edit: self._clear(k, e))
            row = QHBoxLayout()
            row.addWidget(edit, 1)
            row.addWidget(browse)
            row.addWidget(clear)
            form.addRow(label, row)

        layout.addLayout(form)
        note = QLabel(f"Saved directly to {config.ENV_FILE}")
        note.setEnabled(False)
        layout.addWidget(note)
        layout.addWidget(ShortcutsBox("player"))
        layout.addStretch()

    def _save_folder(self, key: str, edit: QLineEdit):
        config.set(key, edit.text().strip())

    def _browse(self, key: str, edit: QLineEdit):
        path = QFileDialog.getExistingDirectory(
            self, "Select folder", edit.text().strip(),
            options=DIALOG_OPTS | QFileDialog.Option.ShowDirsOnly,
        )
        if path:
            edit.setText(path)
            self._save_folder(key, edit)

    def _clear(self, key: str, edit: QLineEdit):
        edit.clear()
        self._save_folder(key, edit)
