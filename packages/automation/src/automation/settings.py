from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (QCheckBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget,
                               QListWidgetItem, QMessageBox, QPlainTextEdit, QPushButton, QSpinBox, QVBoxLayout,
                               QWidget)

from shared import config
from shared.shortcuts import ShortcutsBox

from .core import listings
from .core.base import ConfigError, Settings, load_sources, parse_items, parse_pairs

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
        self._build_options(layout)
        self._refresh()

    # -- the same run options as the web page, stored under the same .env keys
    def _build_options(self, layout: QVBoxLayout) -> None:
        layout.addWidget(QLabel("Sources to run (none ticked = all enabled sources):"))
        self.sources = QListWidget()
        self.sources.itemChanged.connect(self._save_sources)
        layout.addWidget(self.sources, 1)

        form = QFormLayout()
        self.limit, self.workers, self.link_workers = QSpinBox(), QSpinBox(), QSpinBox()
        self.limit.setRange(0, 1_000_000)
        self.limit.setSpecialValueText("No limit")
        self.workers.setRange(1, 32)
        self.link_workers.setRange(1, 16)
        for label, box, key in (("Link limit:", self.limit, "GOBLIN_MAX_LINKS"),
                                ("Download workers:", self.workers, "GOBLIN_DL_WORKERS"),
                                ("Link workers:", self.link_workers, "GOBLIN_LINKS_WORKERS")):
            box.valueChanged.connect(lambda value, key=key: config.set(key, str(value)))
            form.addRow(label, box)
        layout.addLayout(form)

        self.headed = QCheckBox("Show the browser window while downloading")
        self.headed.clicked.connect(lambda on: config.set_flag("GOBLIN_DL_HEADLESS", not on))
        self.refresh = QCheckBox("Refresh cached pages (Fetch Data always does)")
        self.refresh.clicked.connect(lambda on: config.set_flag("GOBLIN_HTTP_REFRESH", on))
        self.skip_local = QCheckBox("Skip items already in these local folders")
        self.skip_local.clicked.connect(lambda on: config.set_flag("GOBLIN_SKIP_LOCAL", on))
        for check in (self.headed, self.refresh, self.skip_local):
            layout.addWidget(check)
        self.local_dirs = QPlainTextEdit(placeholderText="One folder per line (no commas)")
        self.local_dirs.setFixedHeight(70)
        self.local_dirs.textChanged.connect(self._save_dirs)
        layout.addWidget(self.local_dirs)
        layout.addWidget(ShortcutsBox("automation"))

    def _save_dirs(self) -> None:
        dirs = [d.strip() for d in self.local_dirs.toPlainText().splitlines() if d.strip() and "," not in d]
        config.set("GOBLIN_LOCAL_DIRS", ",".join(dirs))

    def _save_sources(self) -> None:
        items = [self.sources.item(i) for i in range(self.sources.count())]
        ticked = [i.text() for i in items if i.checkState() == Qt.CheckState.Checked]
        config.set("GOBLIN_SELECTED_SOURCES", ",".join(ticked))

    def _load_options(self) -> None:
        """Show what .env holds now (the web page may have changed it)."""
        try:
            s = Settings.from_env()
            sources = load_sources(*s.source_files)
        except ConfigError as exc:
            QMessageBox.warning(self, "Automation", str(exc))
            return
        widgets = (self.sources, self.limit, self.workers, self.link_workers, self.local_dirs)
        blockers = [QSignalBlocker(w) for w in widgets]  # loading must not write back
        self.sources.clear()
        for sid, source in sources.items():
            item = QListWidgetItem(sid, self.sources)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            on = sid in s.selected_sources if s.selected_sources else source.enabled
            item.setCheckState(Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)
        self.limit.setValue(s.max_links)
        self.workers.setValue(s.dl_workers)
        self.link_workers.setValue(s.links_workers)
        self.headed.setChecked(not s.dl_headless)
        self.refresh.setChecked(s.http_refresh)
        self.skip_local.setChecked(s.skip_local)
        self.local_dirs.setPlainText("\n".join(s.local_dirs))
        del blockers

    def showEvent(self, event) -> None:
        super().showEvent(event)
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
        self._load_options()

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
