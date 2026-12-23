"""Player GUI (PySide6): gallery + viewer + file queue. All logic lives in archive.py.

`Page` is a plain QWidget, so it runs on its own (`uv run player`) or inside the monolith.
"""

import logging
import multiprocessing as mp
import os
import shutil
import zipfile
import sys
from functools import lru_cache
from pathlib import Path

from shared import config, logging_setup, shortcuts
from shared.paths import output_dir
from PySide6.QtCore import QAbstractListModel, QBuffer, QIODevice, QSize, QSortFilterProxyModel, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QIcon, QImageReader, QPainter, QPixmap
from PySide6.QtMultimedia import QAudioOutput, QMediaDevices, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QListView, QMessageBox,
    QProgressDialog, QProxyStyle, QPushButton, QSizePolicy, QSlider, QStackedWidget, QStyle, QVBoxLayout, QWidget,
)

from .archive import (
    IMAGE_EXTS, MAX_IMAGE, MAX_VIDEO, VIDEO_EXTS, Ingest, clamscan, looks_like_video, compare, delete_file, move_file, save_item,
)

log = logging.getLogger("goblin.player")
THUMB = 160
# Windows' native file dialog can fail or hang (COM); Qt's own dialog doesn't use COM.
DIALOG_OPTS = QFileDialog.Option.DontUseNativeDialog if sys.platform == "win32" else QFileDialog.Option(0)
MEDIA_FILTER = "Images and videos (" + " ".join("*" + e for e in IMAGE_EXTS + VIDEO_EXTS) + ");;All files (*)"
_LOGGING_READY = False


def size_text(n: int) -> str:
    from PySide6.QtCore import QLocale
    return QLocale().formattedDataSize(n)


DISABLED_GREY = "#B4B8BF"


def _std_icon(pixmap: QStyle.StandardPixmap) -> QIcon:
    """Built-in Qt standard icon, so buttons need no external assets."""
    icon = QApplication.style().standardIcon(pixmap)
    grey = icon.pixmap(64, 64)
    painter = QPainter(grey)  # repaint the icon's shape in flat grey for the unclickable state
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    painter.fillRect(grey.rect(), QColor(DISABLED_GREY))
    painter.end()
    icon = QIcon(icon.pixmap(64, 64))
    icon.addPixmap(grey, QIcon.Mode.Disabled)
    return icon


@lru_cache(maxsize=512)  # decode thumbnails lazily, keep the most recent ones
def pixmap(jpeg: bytes | None) -> QPixmap:
    pm = QPixmap()
    if not (jpeg and pm.loadFromData(jpeg)):
        pm = QPixmap(THUMB, THUMB)
        pm.fill(QColor("#23262a"))
    return pm


def _setup_logging() -> None:
    """Configure file logging once, whether embedded in Goblin or run standalone."""
    global _LOGGING_READY
    if _LOGGING_READY:
        return
    _LOGGING_READY = True
    os.environ.setdefault("QT_LOGGING_RULES", "qt.text.font.db=false;qt.gui.icc=false")  # harmless Qt chatter
    logging_setup.setup_logging()


# palette() colours follow the system's light or dark theme
BAR_STYLE = """
#topbar { border-bottom: 1px solid palette(mid); }
#topbar QPushButton { min-height: 30px; min-width: 22px; padding: 0 8px; border: 1px solid transparent; border-radius: 6px; background: transparent; }
#topbar QPushButton:disabled { color: #B4B8BF; }
#topbar QPushButton:hover { background: palette(midlight); border-color: palette(mid); }
#topbar QPushButton:pressed { background: palette(mid); }
#topbar QLineEdit { min-height: 28px; padding: 0 8px; border: 1px solid palette(mid); border-radius: 6px; }
#topbar QLineEdit:focus { border-color: palette(highlight); }
"""


def _divider() -> QFrame:
    line = QFrame()
    line.setFrameShape(QFrame.Shape.VLine)
    line.setStyleSheet("color: palette(mid);")
    line.setFixedHeight(22)
    return line


class ItemModel(QAbstractListModel):
    """Qt only asks for visible rows, so big archives stay smooth."""

    def __init__(self):
        super().__init__()
        self.items = []

    def set_items(self, items) -> None:
        self.beginResetModel()
        self.items = items
        self.endResetModel()

    def rowCount(self, parent=None) -> int:
        return 0 if (parent is not None and parent.isValid()) else len(self.items)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        it = self.items[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return ("▶ " if it.kind == "video" else "") + it.name.rsplit("/", 1)[-1]
        if role == Qt.ItemDataRole.DecorationRole:
            return pixmap(it.thumb)
        if role == Qt.ItemDataRole.ToolTipRole:
            return f"{it.name}\n{size_text(it.size)}  •  {it.date}"


class FitLabel(QLabel):
    """Shows a pixmap scaled down to fit (never scaled up), re-fitting on resize."""

    def __init__(self):
        super().__init__(alignment=Qt.AlignmentFlag.AlignCenter)
        self.pm = None
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.setMinimumSize(200, 150)

    def set_pixmap(self, pm: QPixmap | None) -> None:
        self.pm = pm
        self.fit()

    def fit(self) -> None:
        pm = self.pm
        if pm is None:
            self.clear()
        elif pm.width() > self.width() or pm.height() > self.height():
            self.setPixmap(pm.scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
        else:
            self.setPixmap(pm)

    def resizeEvent(self, e) -> None:
        self.fit()
        super().resizeEvent(e)


class JumpStyle(QProxyStyle):
    """Clicking a slider jumps there (instead of paging)."""

    def styleHint(self, hint, option=None, widget=None, returnData=None):
        if hint == QStyle.StyleHint.SH_Slider_AbsoluteSetButtons:
            return Qt.MouseButton.LeftButton.value
        return super().styleHint(hint, option, widget, returnData)


class Player(QWidget):
    """Qt Multimedia player fed straight from memory (QBuffer) -- no temp file, no extra DLLs."""

    finished = Signal()  # playback reached the end (Viewer returns to the image view)
    failed = Signal(str)  # playback error message

    def __init__(self):
        super().__init__()
        self.video, self.player, self.audio = QVideoWidget(), QMediaPlayer(self), QAudioOutput(self)
        self.player.setAudioOutput(self.audio)
        self.player.setVideoOutput(self.video)
        self.devices = QMediaDevices(self)  # reports devices being connected/disconnected
        self.devices.audioOutputsChanged.connect(self._use_default_output)
        self.buffer = None
        self.play_btn, self.mute_btn = QPushButton(), QPushButton()
        self.play_btn.setIcon(_std_icon(QStyle.StandardPixmap.SP_MediaPlay))
        self.play_btn.setToolTip("Play / Pause")
        self.mute_btn.setIcon(_std_icon(QStyle.StandardPixmap.SP_MediaVolume))
        self.mute_btn.setToolTip("Mute")
        self.slider, self.time = QSlider(Qt.Orientation.Horizontal), QLabel("0:00")
        self.jump = JumpStyle()  # keep a reference
        self.slider.setStyle(self.jump)
        self.time.setFixedWidth(self.time.fontMetrics().horizontalAdvance("000:00 / 000:00") + 8)
        self.time.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.controls = QWidget()  # placed by the Viewer, above the media
        self.controls.setEnabled(False)
        bar = QHBoxLayout(self.controls)
        bar.setContentsMargins(0, 0, 0, 0)
        for w in (self.play_btn, self.slider, self.time, self.mute_btn):
            bar.addWidget(w, 1 if w is self.slider else 0)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.video, 1)

        self.player.durationChanged.connect(lambda d: self.slider.setRange(0, d))
        self.player.positionChanged.connect(self._tick)
        self.player.playbackStateChanged.connect(self._sync_play_icon)
        self.player.errorOccurred.connect(self._on_error)
        self.player.mediaStatusChanged.connect(self._on_status)
        self.slider.sliderMoved.connect(self.player.setPosition)
        self.slider.sliderReleased.connect(lambda: self.player.setPosition(self.slider.value()))
        self.play_btn.clicked.connect(self.toggle)
        self.mute_btn.clicked.connect(self.toggle_mute)

    def _use_default_output(self) -> None:
        """QAudioOutput stays on the device it started with, so move it to the current default."""
        device = QMediaDevices.defaultAudioOutput()
        self.audio.setDevice(device)
        log.info("Audio output: %s", device.description() or "none")

    def _sync_play_icon(self, state) -> None:
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        self.play_btn.setIcon(_std_icon(QStyle.StandardPixmap.SP_MediaPause if playing else QStyle.StandardPixmap.SP_MediaPlay))

    def _tick(self, pos: int) -> None:
        if not self.slider.isSliderDown():
            self.slider.setValue(pos)
        s, d = pos // 1000, self.player.duration() // 1000
        self.time.setText(f"{s // 60}:{s % 60:02d} / {d // 60}:{d % 60:02d}")

    def _on_error(self, err, msg: str) -> None:
        log.warning("Playback error: %s", msg)
        self.failed.emit(msg)

    def _on_status(self, status) -> None:
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            self.stop()
            self.finished.emit()

    def play(self, name: str, data: bytes) -> None:
        self.stop()  # drop any previous buffer/source first
        self._use_default_output()
        self.buffer = QBuffer(self)
        self.buffer.setData(data)
        self.buffer.open(QIODevice.OpenModeFlag.ReadOnly)
        self.player.setSourceDevice(self.buffer, QUrl.fromLocalFile(name))  # the extension hints the format
        self.player.play()

    def stop(self) -> None:
        self.player.stop()
        self.player.setSource(QUrl())
        if self.buffer is not None:
            self.buffer.deleteLater()
            self.buffer = None
        self.slider.setRange(0, 0)
        self.slider.setValue(0)
        self.time.setText("0:00")

    def toggle(self) -> None:
        playing = self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        self.player.pause() if playing else self.player.play()

    def toggle_mute(self) -> None:
        self.audio.setMuted(not self.audio.isMuted())
        muted = self.audio.isMuted()
        self.mute_btn.setIcon(_std_icon(QStyle.StandardPixmap.SP_MediaVolumeMuted if muted else QStyle.StandardPixmap.SP_MediaVolume))

    def seek(self, delta_ms: int) -> None:
        self.player.setPosition(max(0, self.player.position() + delta_ms))


class Viewer(QWidget):
    back, save = Signal(), Signal(object)

    def __init__(self):
        super().__init__()
        self.items, self.i = [], 0
        self.wheel = 0  # scroll distance not yet turned into a step
        self.back_btn = QPushButton(_std_icon(QStyle.StandardPixmap.SP_ArrowBack), "Back to gallery")
        self.prev_btn = QPushButton(_std_icon(QStyle.StandardPixmap.SP_MediaSkipBackward), "Prev")
        self.play_btn = QPushButton(_std_icon(QStyle.StandardPixmap.SP_MediaPlay), "Play")
        self.next_btn = QPushButton(_std_icon(QStyle.StandardPixmap.SP_MediaSkipForward), "Next")
        self.save_btn, self.name = QPushButton(_std_icon(QStyle.StandardPixmap.SP_DialogSaveButton), "Save As..."), QLabel(alignment=Qt.AlignmentFlag.AlignCenter)
        self.name.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        for btn, tip in ((self.back_btn, "Back to gallery (Esc)"), (self.prev_btn, "Previous item (Left)"),
                         (self.play_btn, "Play / Stop video"), (self.next_btn, "Next item (Right)"),
                         (self.save_btn, "Save As...")):
            btn.setText("")  # icon only, so everything fits on one row
            btn.setToolTip(tip)
        self.back_btn.setText("Back")
        self.save_btn.setText("Save")
        self.image, self.player = FitLabel(), Player()
        self.stack = QStackedWidget()
        self.stack.addWidget(self.image)
        self.stack.addWidget(self.player)
        self.tools = QWidget()
        row = QHBoxLayout(self.tools)
        row.setContentsMargins(0, 0, 0, 0)
        for w in (self.back_btn, self.prev_btn, self.play_btn, self.next_btn):
            row.addWidget(w)
        row.addWidget(_divider())
        row.addWidget(self.player.controls, 1)  # seek bar takes the free space
        row.addWidget(_divider())
        row.addWidget(self.save_btn)
        keep = self.player.play_btn.sizePolicy()
        keep.setRetainSizeWhenHidden(True)
        self.player.play_btn.setSizePolicy(keep)
        self.player.play_btn.hide()  # pause button only shows while a video plays
        self.meta = QLabel(alignment=Qt.AlignmentFlag.AlignCenter)
        self.meta.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        lay = QVBoxLayout(self)
        lay.addWidget(self.stack, 1)
        lay.addWidget(self.name)
        lay.addWidget(self.meta)

        self.back_btn.clicked.connect(self.back)
        self.prev_btn.clicked.connect(lambda: self.go(-1))
        self.next_btn.clicked.connect(lambda: self.go(1))
        self.play_btn.clicked.connect(self.toggle_play)
        self.save_btn.clicked.connect(lambda: self.items and self.save.emit(self.items[self.i]))
        self.player.finished.connect(self.stop)
        self.player.failed.connect(lambda msg: self.meta.setText(f"Can't play: {msg}"))

    @property
    def playing(self) -> bool:
        return self.stack.currentWidget() is self.player

    def show_items(self, items, i: int) -> None:
        self.items, self.i = items, i
        self.render()

    def wheelEvent(self, event) -> None:
        """Wheel down: next item. Wheel up: previous item."""
        delta = event.angleDelta().y()
        if delta * self.wheel < 0:  # direction changed
            self.wheel = 0
        self.wheel += delta
        if abs(self.wheel) >= 120:  # one mouse notch; touchpads send many small deltas
            self.go(-1 if self.wheel > 0 else 1)
            self.wheel = 0
        event.accept()

    def go(self, d: int) -> None:
        if 0 <= self.i + d < len(self.items):
            self.i += d
            self.render()

    def render(self) -> None:
        self.stop()
        it = self.items[self.i]
        log.info("Viewing %s '%s' (%d/%d)", it.kind, it.name, self.i + 1, len(self.items))
        self.name.setText(f"{it.name}   ({self.i + 1} / {len(self.items)})")
        self.details = (f"From: {it.source.name}  |  " if it.entry is not None else "") + f"{size_text(it.size)}  |  {it.date}"
        self.meta.setText(self.details)
        self.prev_btn.setEnabled(self.i > 0)
        self.next_btn.setEnabled(self.i < len(self.items) - 1)
        self.play_btn.setEnabled(it.kind == "video")  # greyed out, not hidden, for images
        self.image.set_pixmap(pixmap(it.thumb))  # instant preview, replaced below for images
        if it.kind == "image":
            self.load_image(it)

    def load_image(self, it) -> None:
        try:
            buf = QBuffer()
            buf.setData(it.read(MAX_IMAGE))
            buf.open(QIODevice.OpenModeFlag.ReadOnly)
            reader = QImageReader(buf)
            reader.setAutoTransform(True)  # EXIF rotation; Qt also enforces its own pixel-allocation limit
            img = reader.read()
            if img.isNull():
                raise ValueError(reader.errorString())
            self.image.set_pixmap(QPixmap.fromImage(img))
        except Exception as e:
            log.warning("Couldn't show '%s': %s", it.name, e)
            self.meta.setText(f"Couldn't show this image: {e}")

    def toggle_play(self) -> None:
        if self.playing:
            return self.stop()
        it = self.items[self.i]
        try:
            data = it.read(MAX_VIDEO)
            if not looks_like_video(data[:16]):
                raise ValueError("not a recognised video container")
        except Exception as e:
            QMessageBox.warning(self, "Can't play", str(e))
            return
        log.info("Playing '%s'", it.name)
        self.stack.setCurrentWidget(self.player)
        self.meta.setText(self.details)
        self.player.controls.setEnabled(True)
        self.player.play(it.name, data)
        self.play_btn.setIcon(_std_icon(QStyle.StandardPixmap.SP_MediaStop))
        self.player.play_btn.show()

    def stop(self) -> None:
        if self.playing:
            self.player.stop()
            self.stack.setCurrentWidget(self.image)
        self.player.controls.setEnabled(False)
        self.play_btn.setIcon(_std_icon(QStyle.StandardPixmap.SP_MediaPlay))
        self.player.play_btn.hide()


class Page(QWidget):
    """The Player UI as a Goblin page (was the original QMainWindow)."""

    def __init__(self):
        super().__init__()
        _setup_logging()
        self.setWindowTitle("Goblin Player")
        self.resize(1180, 780)
        self.queue, self.pos, self.pool, self.ingest, self.dlg = [], -1, None, None, None
        self.timer = QTimer(self, interval=50)
        self.timer.timeout.connect(self.poll)

        self.model = ItemModel()
        self.proxy = QSortFilterProxyModel(self)
        self.proxy.setSourceModel(self.model)
        self.proxy.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.gallery = QListView()
        self.gallery.setModel(self.proxy)
        self.gallery.setViewMode(QListView.ViewMode.IconMode)
        self.gallery.setIconSize(QSize(THUMB, THUMB))
        self.gallery.setGridSize(QSize(THUMB + 24, THUMB + 44))
        self.gallery.setResizeMode(QListView.ResizeMode.Adjust)
        self.gallery.setMovement(QListView.Movement.Static)
        self.gallery.setUniformItemSizes(True)
        self.gallery.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.gallery.setVerticalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        self.gallery.setFrameShape(QListView.Shape.NoFrame)
        self.viewer = Viewer()
        self.pages = QStackedWidget()
        self.pages.addWidget(self.gallery)
        self.pages.addWidget(self.viewer)

        def button(icon, tip: str, slot) -> QPushButton:
            b = QPushButton(_std_icon(icon), "")
            b.setToolTip(tip)
            b.clicked.connect(lambda: slot())
            return b

        SP = QStyle.StandardPixmap
        open_zip = button(SP.SP_FileIcon, "Open ZIP(s)...", lambda: self.open_dialog(True))
        open_media = button(SP.SP_DirOpenIcon, "Open Images/Videos...", lambda: self.open_dialog(False))
        self.act_prev = button(SP.SP_ArrowLeft, "Previous file", lambda: self.step(-1))
        self.act_next = button(SP.SP_ArrowRight, "Next file", lambda: self.step(1))
        self.act_move = button(SP.SP_DirLinkIcon, "Move file to destination...", self.move_current)
        open_zip.setText("Open ZIP")
        open_media.setText("Open media")
        self.act_move.setText("Move")
        self.act_delete = button(SP.SP_TrashIcon, "Delete file (Del)", self.delete_current)
        self.act_delete.setText("Delete")
        self.label = QLabel("No files opened")
        self.label.setContentsMargins(6, 2, 6, 2)
        self.scan = QCheckBox("ClamAV")
        self.scan.setEnabled(bool(shutil.which("clamdscan") or shutil.which("clamscan")))
        self.search = QLineEdit(placeholderText="Search name (try .mp4 or .jpg)...", clearButtonEnabled=True)
        self.search.setFixedWidth(280)
        self.search.textChanged.connect(self.proxy.setFilterFixedString)

        self.gallery_tools = QWidget()  # swapped with viewer.tools depending on the page
        row = QHBoxLayout(self.gallery_tools)
        row.setContentsMargins(0, 0, 0, 0)
        row.addStretch(1)
        row.addWidget(self.scan)
        row.addWidget(self.search)

        topbar = QWidget(objectName="topbar")
        topbar.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        topbar.setStyleSheet(BAR_STYLE)  # scoped here so dialogs keep their normal look
        bar = QHBoxLayout(topbar)
        bar.setContentsMargins(8, 6, 8, 6)
        bar.setSpacing(4)
        for w in (open_zip, open_media, _divider(), self.act_prev, self.act_next, self.act_move, self.act_delete, _divider()):
            bar.addWidget(w)
        bar.addWidget(self.gallery_tools, 1)
        bar.addWidget(self.viewer.tools, 1)

        self.status = QLabel(" ")
        self.status.setContentsMargins(6, 2, 6, 2)
        self._clear_status = QTimer(self)
        self._clear_status.setSingleShot(True)
        self._clear_status.timeout.connect(lambda: self.status.setText(" "))

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(topbar)
        lay.addWidget(self.pages, 1)
        foot = QHBoxLayout()
        foot.addWidget(self.label)
        foot.addWidget(self.status, 1)
        lay.addLayout(foot)

        self.gallery.clicked.connect(self.open_viewer)
        self.viewer.back.connect(self.show_gallery)
        self.viewer.save.connect(self.save_as)
        seek = self.viewer.player.seek
        made = shortcuts.bind(self, "player", {
            "open_zip": open_zip.click, "open_media": open_media.click,
            "prev_file": self.act_prev.click, "next_file": self.act_next.click,  # click() skips disabled buttons
            "move": self.act_move.click, "delete": self.act_delete.click,
            "search": self.search.setFocus, "save": self.viewer.save_btn.click,
            "prev_item": lambda: seek(-5000) if self.viewer.playing else self.viewer.go(-1),
            "next_item": lambda: seek(5000) if self.viewer.playing else self.viewer.go(1),
            "play": self.space_pressed,
            "mute": lambda: self.viewer.playing and self.viewer.player.toggle_mute(),
            "back": self.show_gallery,
        }, tips={
            "open_zip": (open_zip, "Open ZIP(s)"), "open_media": (open_media, "Open images/videos"),
            "prev_file": (self.act_prev, "Previous file"), "next_file": (self.act_next, "Next file"),
            "move": (self.act_move, "Move file"), "delete": (self.act_delete, "Delete file"),
            "prev_item": (self.viewer.prev_btn, "Previous item"), "next_item": (self.viewer.next_btn, "Next item"),
            "play": (self.viewer.play_btn, "Play / Stop video"), "back": (self.viewer.back_btn, "Back to gallery"),
            "save": (self.viewer.save_btn, "Save As"),
        })
        # these only work while viewing, so they never steal the gallery's keys
        self.keys = [made[a] for a in ("save", "prev_item", "next_item", "play", "mute", "back")]
        self.show_gallery()

        app = QApplication.instance()  # Goblin owns the app; make sure the pool dies with it
        if app is not None:
            app.aboutToQuit.connect(self.shutdown)

    # -- helpers -----------------------------------------------------------------
    def say(self, text: str, ms: int = 8000) -> None:
        self.status.setText(text)
        self._clear_status.start(ms)

    def refresh(self) -> None:
        busy = self.ingest is not None
        n, cur = len(self.queue), (self.queue[self.pos] if 0 <= self.pos < len(self.queue) else None)
        self.act_prev.setEnabled(not busy and self.pos > 0)
        self.act_next.setEnabled(not busy and self.pos < n - 1)
        self.act_move.setEnabled(not busy and cur is not None)
        self.act_delete.setEnabled(not busy and cur is not None)
        self.label.setText(f"File {self.pos + 1} of {n}: {cur.name}" if cur else "No files opened")

    def show_gallery(self) -> None:
        self.viewer.stop()
        self.pages.setCurrentWidget(self.gallery)
        self.viewer.tools.hide()
        self.gallery_tools.show()
        for k in self.keys:  # viewer shortcuts must not steal the gallery's arrow keys
            k.setEnabled(False)

    def open_viewer(self, index) -> None:
        items = [self.model.items[self.proxy.mapToSource(self.proxy.index(r, 0)).row()] for r in range(self.proxy.rowCount())]
        if not (0 <= index.row() < len(items)):
            return
        self.viewer.show_items(items, index.row())
        self.pages.setCurrentWidget(self.viewer)
        self.gallery_tools.hide()
        self.viewer.tools.show()
        for k in self.keys:
            k.setEnabled(True)

    # -- queue ----------------------------------------------------------------------
    def open_dialog(self, zips: bool) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Open ZIP file(s)" if zips else "Open images/videos", config.get("PLAYER_DEFAULT_OPEN_DIR"),
            "ZIP archives (*.zip)" if zips else MEDIA_FILTER, options=DIALOG_OPTS)
        chosen = [Path(p) for p in paths]
        if not chosen:
            return
        new = [p for p in chosen if p not in self.queue]
        self.queue += new
        if new:
            log.info("Queued %s", ", ".join(p.name for p in new))
        if self.ingest:
            self.cancel()
        self.search.clear()  # an old filter could hide everything in the new file
        self.pos = self.queue.index(chosen[0])  # show what was just picked, even if already queued
        self.load_current()

    def step(self, d: int) -> None:
        if 0 <= self.pos + d < len(self.queue):
            self.pos += d
            self.load_current()

    def load_current(self) -> None:
        while self.pos >= 0 and not self.queue[self.pos].is_file():
            QMessageBox.warning(self, "File missing", f"'{self.queue[self.pos].name}' no longer exists; removed from queue.")
            del self.queue[self.pos]
            self.pos = min(self.pos, len(self.queue) - 1)
        if self.pos < 0:
            self.model.set_items([])
            return self.refresh()
        path = self.queue[self.pos]
        self.show_gallery()
        log.info("Opening %s", path)
        if self.scan.isChecked():
            try:
                threat = clamscan(path)
            except Exception as e:  # ClamAV missing/broken/timed out: never crash the open path
                log.warning("ClamAV scan failed for %s: %s", path, e)
                QMessageBox.warning(self, "ClamAV scan failed", f"{path.name}\n\n{e}\n\nOpening without scanning.")
                threat = None
            if threat:
                QMessageBox.critical(self, "ClamAV flagged this file", f"{path.name}\n\n{threat}\n\nRefusing to open it.")
                self.model.set_items([])
                return self.refresh()
        try:
            self.pool = self.pool or mp.get_context("spawn").Pool(min(8, os.cpu_count() or 2))
            self.ingest = Ingest(self.pool, path)
        except Exception as e:  # UnsafeArchive, BadZipFile, unsupported/oversized file...
            return self.fail(path, e)
        self.dlg = QProgressDialog(f"Reading {path.name}…", "Cancel", 0, max(self.ingest.total, 1), self)
        self.dlg.setWindowModality(Qt.WindowModality.WindowModal)
        self.dlg.setMinimumDuration(300)
        self.dlg.canceled.connect(self.cancel)
        self.refresh()
        self.timer.start()

    def fail(self, path: Path, e: Exception) -> None:
        log.warning("Refused/failed %s: %s", path.name, e)
        QMessageBox.critical(self, "Couldn't open", f"{path.name}\n\n{e}")
        self.ingest = None
        self._close_dialog()
        self.model.set_items([])
        self.refresh()

    def _close_dialog(self) -> None:
        dlg, self.dlg = self.dlg, None
        if dlg is None:
            return
        try:
            dlg.canceled.disconnect()
        except (RuntimeError, TypeError):
            pass
        dlg.close()
        dlg.deleteLater()

    def cancel(self) -> None:
        log.info("Cancelled by user")
        self.timer.stop()
        self.ingest = None
        if self.pool:  # queued thumbnail jobs can't be cancelled individually -> recycle the pool
            self.pool.terminate()
            self.pool = None
        self._close_dialog()
        self.refresh()

    def poll(self) -> None:
        ing = self.ingest
        if ing is None:
            return self.timer.stop()
        finished = ing.poll()
        if self.dlg is not None:
            self.dlg.setValue(ing.done)
        if not finished:
            return
        self.timer.stop()
        if ing.stalled and self.pool:
            self.pool.terminate()
            self.pool = None
        self._close_dialog()
        self.ingest = None
        self.model.set_items(ing.items)
        notes = ing.notes + ing.errors
        log.info("%s -> %d items, %d notes/errors", ing.path.name, len(ing.items), len(notes))
        self.say(f"{len(ing.items)} item(s) from {ing.path.name}" + (f" ({len(notes)} skipped/failed)" if notes else ""))
        if notes:
            box = QMessageBox(QMessageBox.Icon.Warning, "Opened with notes", f"Opened {len(ing.items)} item(s); {len(notes)} skipped or failed.", parent=self)
            box.setDetailedText("\n".join(notes))
            box.exec()
        self.refresh()

    # -- save / move ----------------------------------------------------------------
    def pick_dir(self, title: str, key: str) -> str:
        start = config.get(key) or config.get("PLAYER_DEFAULT_MOVE_DIR")
        if not start:  # nothing configured: offer data/outputs/player
            fallback = output_dir("player")
            fallback.mkdir(parents=True, exist_ok=True)
            start = str(fallback)
        return QFileDialog.getExistingDirectory(self, title, start, options=DIALOG_OPTS | QFileDialog.Option.ShowDirsOnly)

    def with_overwrite_prompt(self, action, new, dest_dir: Path):
        """Run action(overwrite, keep_both); if the target exists ask first. Returns the result or None."""
        try:
            try:
                return action(False, False)
            except FileExistsError as e:
                box = QMessageBox(QMessageBox.Icon.Question, "File exists", f"'{e}' already exists.", parent=self)
                try:  # show what is in the other file before choosing
                    summary, details = compare(new, Path(dest_dir) / str(e))
                except (OSError, ValueError, zipfile.BadZipFile) as err:
                    summary, details = f"Could not compare the files: {err}", ""
                box.setInformativeText(summary)
                if details:
                    box.setDetailedText(details)
                overwrite = box.addButton("Overwrite", QMessageBox.ButtonRole.DestructiveRole)
                keep = box.addButton("Keep both", QMessageBox.ButtonRole.AcceptRole)
                cancel = box.addButton(QMessageBox.StandardButton.Cancel)
                view = None
                if isinstance(new, Path):  # whole files (Move): their media can be shown side by side
                    view = box.addButton("View media...", QMessageBox.ButtonRole.ActionRole)
                box.setDefaultButton(keep)  # Enter never destroys anything
                box.setEscapeButton(cancel)
                box.exec()
                clicked = box.clickedButton()
                choice = "overwrite" if clicked is overwrite else "keep" if clicked is keep else None
                if view is not None and clicked is view:
                    from .compare_view import CompareDialog  # imported here: it imports this module
                    dialog = CompareDialog(self, new, Path(dest_dir) / str(e))
                    dialog.exec()
                    choice = dialog.choice
                if choice is None:
                    return None
                return action(choice == "overwrite", choice == "keep")
        except (OSError, ValueError) as e:
            log.warning("Operation failed: %s", e)
            QMessageBox.critical(self, "Failed", str(e))

    def save_as(self, item) -> None:
        if dest := self.pick_dir("Choose a destination folder", "PLAYER_DEFAULT_SAVE_DIR"):
            if out := self.with_overwrite_prompt(lambda ow, keep: save_item(item, Path(dest), ow, keep), item, Path(dest)):
                self.say(f"Saved to {out}")

    def move_current(self) -> None:
        if self.ingest or not (0 <= self.pos < len(self.queue)):
            return
        src = self.queue[self.pos]
        # A configured move folder is used directly; only ask when none is set
        if not (dest := config.get("PLAYER_DEFAULT_MOVE_DIR") or self.pick_dir("Move to destination", "PLAYER_DEFAULT_MOVE_DIR")):
            return
        dest_dir = Path(dest)
        if not dest_dir.is_dir():  # otherwise the file would be renamed to the folder's name
            QMessageBox.critical(self, "Failed", f"Move folder not found:\n{dest_dir}\n\nCheck Player settings.")
            return
        if src.resolve().parent == dest_dir.resolve():
            self.say(f"'{src.name}' is already in that folder")
            return
        self.show_gallery()
        if out := self.with_overwrite_prompt(lambda ow, keep: move_file(src, dest_dir, ow, keep), src, dest_dir):
            del self.queue[self.pos]
            self.pos = min(self.pos, len(self.queue) - 1)
            self.say(f"Moved '{src.name}' to {out.parent}")
            self.load_current()

    def space_pressed(self) -> None:
        """Space: start the video, then pause / resume it."""
        if self.pages.currentWidget() is not self.viewer:
            return
        if self.viewer.playing:
            self.viewer.player.toggle()
        else:
            self.viewer.play_btn.click()  # does nothing for images (button is disabled)

    def delete_current(self) -> None:
        if self.ingest or not (0 <= self.pos < len(self.queue)):
            return
        src = self.queue[self.pos]
        trash = Path(config.get("PLAYER_DEFAULT_DELETE_DIR") or output_dir("player") / "deleted")
        if QMessageBox.question(
                self, "Delete file", f"Delete '{src.name}'?\n\nIt will be moved to:\n{trash}",
                defaultButton=QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        self.show_gallery()  # stops playback so the file is released
        try:
            out = delete_file(src, trash)
        except (OSError, ValueError) as e:
            log.warning("Delete failed: %s", e)
            QMessageBox.critical(self, "Failed", str(e))
            return
        del self.queue[self.pos]
        self.pos = min(self.pos, len(self.queue) - 1)
        self.say(f"Deleted '{src.name}' (moved to {out.parent})")
        self.load_current()

    def shutdown(self) -> None:
        """Stop playback and kill workers (called on window close and app quit)."""
        self.timer.stop()
        self.viewer.stop()
        self.ingest = None
        self._close_dialog()
        if self.pool:
            self.pool.terminate()
            self.pool = None

    def closeEvent(self, e) -> None:
        self.shutdown()
        super().closeEvent(e)
