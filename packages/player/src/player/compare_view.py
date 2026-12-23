"""Side-by-side view of two files with the same name, so you can see what you would replace."""

import logging
import multiprocessing as mp
import zipfile
import zlib
from pathlib import Path

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import QColor, QIcon
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
                               QVBoxLayout)

from .archive import Ingest
from .ui import Viewer, pixmap

log = logging.getLogger("goblin.player")
ONLY_HERE = QColor(255, 176, 0, 90)


def fingerprints(path: Path, items: list) -> list[tuple[int, int]]:
    """(size, CRC32) per item: matches by content, whatever the item is called."""
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as zf:  # the zip already stores the CRC: nothing to unpack
            infos = zf.infolist()
            return [(i.size, infos[i.entry].CRC) for i in items]
    crc = 0
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            crc = zlib.crc32(chunk, crc)
    return [(i.size, crc) for i in items]


class CompareDialog(QDialog):
    """After exec(), .choice is "overwrite", "keep" or None (cancel)."""

    def __init__(self, parent, new: Path, old: Path):
        super().__init__(parent)
        self.setWindowTitle("Compare files")
        self.resize(1000, 640)
        self.choice = None
        self.paths = (Path(new), Path(old))
        self.pool = mp.get_context("spawn").Pool(2)  # decode outside the app, like the gallery does
        self.jobs, self.titles, self.lists = [], [], []

        columns = QHBoxLayout()
        for heading, path in zip(("File you are moving", "File already there"), self.paths):
            title = QLabel(f"<b>{heading}</b>")
            grid = QListWidget()
            grid.setViewMode(QListWidget.ViewMode.IconMode)
            grid.setResizeMode(QListWidget.ResizeMode.Adjust)
            grid.setMovement(QListWidget.Movement.Static)
            grid.setIconSize(QSize(140, 140))
            grid.setWordWrap(True)
            grid.setGridSize(QSize(160, 185))
            column = QVBoxLayout()
            column.addWidget(title)
            column.addWidget(grid, 1)
            columns.addLayout(column)
            self.titles.append(title)
            self.lists.append(grid)
            try:
                job = Ingest(self.pool, path)
            except Exception as e:  # damaged or unsupported file: say so, keep the other side usable
                log.warning("Compare could not open %s: %s", path, e)
                title.setText(f"<b>{heading}</b><br>Can't open this file")
                job = None
            self.jobs.append((heading, path, job))

        buttons = QDialogButtonBox()
        for text, choice, role in (("Keep both", "keep", QDialogButtonBox.ButtonRole.AcceptRole),
                                   ("Overwrite", "overwrite", QDialogButtonBox.ButtonRole.DestructiveRole)):
            button = buttons.addButton(text, role)
            button.clicked.connect(lambda _=False, c=choice: self.pick(c))
        buttons.addButton(QDialogButtonBox.StandardButton.Cancel).clicked.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(columns, 1)
        layout.addWidget(QLabel("Highlighted = only in that file. Double-click to view or play."))
        layout.addWidget(buttons)
        self.timer = QTimer(self, interval=50)
        self.timer.timeout.connect(self.poll)
        self.timer.start()
        self.finished.connect(self.cleanup)

    def poll(self) -> None:
        running = [job for _, _, job in self.jobs if job and not job.poll()]
        if running:
            return
        self.timer.stop()
        prints = [fingerprints(path, job.items) if job else None for _, path, job in self.jobs]
        for side, (heading, path, job) in enumerate(self.jobs):
            if not job:
                continue
            other = prints[1 - side]
            st = path.stat()
            self.titles[side].setText(f"<b>{heading}</b><br>{st.st_size / (1 << 20):.1f} MB, {len(job.items)} item(s)")
            grid = self.lists[side]
            for item, mark in zip(job.items, prints[side]):
                cell = QListWidgetItem(QIcon(pixmap(item.thumb)), item.name, grid)
                cell.setToolTip(f"{item.name}\n{item.date}")
                if other is not None and mark not in other:
                    cell.setBackground(ONLY_HERE)
            grid.itemDoubleClicked.connect(lambda cell, g=grid, items=job.items: self.preview(items, g.row(cell)))

    def preview(self, items: list, index: int) -> None:
        dialog, viewer = QDialog(self), Viewer()
        dialog.resize(800, 600)
        viewer.back_btn.hide()
        viewer.save_btn.hide()
        layout = QVBoxLayout(dialog)
        layout.addWidget(viewer.tools)
        layout.addWidget(viewer, 1)
        viewer.show_items(items, index)
        dialog.exec()
        viewer.stop()

    def pick(self, choice: str) -> None:
        self.choice = choice
        self.accept()

    def cleanup(self) -> None:
        self.timer.stop()
        self.pool.terminate()
