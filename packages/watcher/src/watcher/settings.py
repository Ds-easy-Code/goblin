import os

from PySide6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QFileDialog,
    QListWidget,
)

from shared import config


class WatchdogTab(QWidget):
    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Folders to watch:"))

        folder_row = QHBoxLayout()
        self.folder_list = QListWidget()
        folder_row.addWidget(self.folder_list, 1)

        btn_col = QVBoxLayout()
        add_btn = QPushButton("Add")
        remove_btn = QPushButton("Remove")
        add_btn.clicked.connect(self._add_folder)
        remove_btn.clicked.connect(self._remove_folder)
        btn_col.addWidget(add_btn)
        btn_col.addWidget(remove_btn)
        btn_col.addStretch()
        folder_row.addLayout(btn_col)

        layout.addLayout(folder_row)
        layout.addStretch()

        self._load_from_env()

    def _load_from_env(self):
        value = config.get("GOBLIN_WATCHDOG_FOLDERS")
        for path in filter(None, value.split(os.pathsep)):
            self.folder_list.addItem(path)

    def _save_to_env(self):
        paths = [self.folder_list.item(i).text() for i in range(self.folder_list.count())]
        config.set("GOBLIN_WATCHDOG_FOLDERS", os.pathsep.join(paths))

    def _add_folder(self):
        path = QFileDialog.getExistingDirectory(self, "Select Folder")
        if not path:
            return
        existing = [self.folder_list.item(i).text() for i in range(self.folder_list.count())]
        if path not in existing:
            self.folder_list.addItem(path)
            self._save_to_env()

    def _remove_folder(self):
        item = self.folder_list.currentItem()
        if not item:
            return
        self.folder_list.takeItem(self.folder_list.row(item))
        self._save_to_env()
