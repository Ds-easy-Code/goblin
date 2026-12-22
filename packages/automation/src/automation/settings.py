from PySide6.QtWidgets import (QFileDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget, QMessageBox,
                               QPushButton, QVBoxLayout, QWidget)

from shared import config

from .core import listings
from .core.base import parse_items, parse_pairs

DEFAULT_DOWNLOADS = "data/outputs/automation/downloads"


class AutomationTab(QWidget):
    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("URLs added here (Fetch Data also runs every enabled source in your own config):"))
        self.list = QListWidget()
        layout.addWidget(self.list, 1)
        row = QHBoxLayout()
        self.url = QLineEdit(placeholderText="https://example.com/forum/1-category/")
        self.items = QLineEdit("20", placeholderText="20, 51-100 or new:20")
        self.items.setFixedWidth(100)
        add, remove = QPushButton("Add / update"), QPushButton("Remove")
        add.clicked.connect(self._add)
        remove.clicked.connect(self._remove)
        for widget in (self.url, self.items, add, remove):
            row.addWidget(widget)
        layout.addLayout(row)
        folder_row = QHBoxLayout()
        self.folder = QLineEdit(config.get("GOBLIN_DOWNLOAD_DIR", DEFAULT_DOWNLOADS))
        self.folder.editingFinished.connect(
            lambda: config.set("GOBLIN_DOWNLOAD_DIR", self.folder.text().strip() or DEFAULT_DOWNLOADS))
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse)
        for widget in (QLabel("Download folder:"), self.folder, browse):
            folder_row.addWidget(widget)
        layout.addLayout(folder_row)
        self._refresh()

    def _specs(self) -> dict[str, str]:
        return parse_pairs(config.get("GOBLIN_SOURCE_ITEMS"))

    def _write_specs(self, specs: dict[str, str]) -> None:
        config.set("GOBLIN_SOURCE_ITEMS", ",".join(f"{k}={v}" for k, v in specs.items()))

    def _refresh(self) -> None:
        self.list.clear()
        specs = self._specs()
        for sid, url in listings.load().items():
            self.list.addItem(f"{sid}  [{specs.get(sid, 'default')}]  {url}")

    def _add(self) -> None:
        url = self.url.text().strip()
        if not url.startswith(("http://", "https://")):
            return
        try:
            spec = self.items.text().strip() or "20"
            parse_items(spec)
            sid = listings.add(url)
            self._write_specs({**self._specs(), sid: spec})
        except Exception as exc:
            QMessageBox.warning(self, "Automation", str(exc))
            return
        self.url.clear()
        self._refresh()

    def _remove(self) -> None:
        if not (item := self.list.currentItem()):
            return
        sid = item.text().split()[0]
        listings.save({k: v for k, v in listings.load().items() if k != sid})
        self._write_specs({k: v for k, v in self._specs().items() if k != sid})
        self._refresh()

    def _browse(self) -> None:
        if path := QFileDialog.getExistingDirectory(self, "Download folder", self.folder.text()):
            self.folder.setText(path)
            config.set("GOBLIN_DOWNLOAD_DIR", path)
