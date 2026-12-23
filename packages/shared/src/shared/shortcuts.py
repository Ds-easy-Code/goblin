"""Keyboard shortcuts per page: one list of actions drives the keys, tooltips, Settings boxes and F1 help.

Only changed keys are stored, in .env as ``<PAGE>_SHORTCUTS``. An empty key turns a shortcut off.
"""

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (QGridLayout, QGroupBox, QKeySequenceEdit, QLabel, QMessageBox, QPushButton, QWidget)

from shared import config

HELP_KEY = "F1"  # fixed, so the list of shortcuts can always be found
PAGES: dict[str, tuple[tuple[str, str, str], ...]] = {  # page -> (action id, label, default key)
    "player": (
        ("open_zip", "Open ZIPs", "Ctrl+O"), ("open_media", "Open images/videos", "Ctrl+Shift+O"),
        ("prev_file", "Previous file", "PgUp"), ("next_file", "Next file", "PgDown"),
        ("move", "Move file", "Ctrl+M"), ("delete", "Delete file", "Del"),
        ("search", "Search", "Ctrl+F"), ("save", "Save item", "Ctrl+S"),
        ("prev_item", "Previous item / seek back", "Left"), ("next_item", "Next item / seek forward", "Right"),
        ("play", "Play / pause", "Space"), ("mute", "Mute", "M"), ("back", "Back to gallery", "Esc"),
    ),
    "automation": (("fetch", "Fetch Data", "Ctrl+Shift+F"), ("download", "Download Files", "Ctrl+D"),
                   ("stop", "Stop", "Ctrl+.")),
}


class _Notifier(QObject):
    changed = Signal(str)  # page whose keys changed


notifier = _Notifier()


def load(page: str) -> dict[str, str]:
    saved = config.get_json(f"{page.upper()}_SHORTCUTS", {})
    saved = saved if isinstance(saved, dict) else {}
    return {aid: str(saved.get(aid, default)) for aid, _, default in PAGES[page]}


def save(page: str, keys: dict[str, str]) -> None:
    changed = {aid: keys[aid] for aid, _, default in PAGES[page] if keys[aid] != default}
    config.set_json(f"{page.upper()}_SHORTCUTS", changed)
    notifier.changed.emit(page)


def conflict(page: str, action: str, key: str) -> str | None:
    """Label of whatever already uses `key` on this page, or None."""
    if not key:
        return None
    if key == HELP_KEY:
        return "Shortcut help"
    keys = load(page)
    return next((label for aid, label, _ in PAGES[page] if aid != action and keys[aid] == key), None)


def bind(widget: QWidget, page: str, slots: dict, tips: dict | None = None) -> dict[str, QShortcut]:
    """Create the page's shortcuts on `widget`; `tips` maps action id -> (button, tooltip text)."""
    made = {}
    for aid, _, _ in PAGES[page]:
        made[aid] = QShortcut(widget)
        made[aid].setAutoRepeat(aid in ("prev_item", "next_item"))  # holding Del or Space must not repeat
        made[aid].activated.connect(slots[aid])

    def apply(changed: str = page) -> None:
        if changed != page:
            return
        keys = load(page)
        for aid, shortcut in made.items():
            shortcut.setKey(QKeySequence(keys[aid]))
        for aid, (button, text) in (tips or {}).items():
            button.setToolTip(f"{text} ({keys[aid]})" if keys[aid] else text)

    def show_help() -> None:
        keys = load(page)
        rows = "".join(f"<tr><td>{label}&nbsp;&nbsp;&nbsp;</td><td><b>{keys[aid] or 'off'}</b></td></tr>"
                       for aid, label, _ in PAGES[page])
        QMessageBox.information(widget, "Keyboard shortcuts", f"<table>{rows}</table>")

    QShortcut(QKeySequence(HELP_KEY), widget).activated.connect(show_help)
    notifier.changed.connect(apply)
    widget.destroyed.connect(lambda: notifier.changed.disconnect(apply))
    apply()
    return made


class ShortcutsBox(QGroupBox):
    """The Settings section for one page's keys."""

    def __init__(self, page: str):
        super().__init__("Shortcuts (F1 on the page lists them)")
        self.page, self.edits = page, {}
        grid = QGridLayout(self)
        actions = PAGES[page]
        half = (len(actions) + 1) // 2  # two columns keep the tab short
        for n, (aid, label, _) in enumerate(actions):
            edit = QKeySequenceEdit()
            edit.setMaximumSequenceLength(1)
            edit.setClearButtonEnabled(True)
            row, col = n % half, 2 * (n // half)
            grid.addWidget(QLabel(label), row, col)
            grid.addWidget(edit, row, col + 1)
            edit.editingFinished.connect(lambda a=aid: self._changed(a))
            edit.keySequenceChanged.connect(lambda seq, a=aid: seq.isEmpty() and self._changed(a))
            self.edits[aid] = edit
        reset = QPushButton("Reset to defaults")
        reset.clicked.connect(self._reset)
        grid.addWidget(reset, half, 0)
        self._show()

    def _show(self) -> None:
        keys = load(self.page)
        for aid, edit in self.edits.items():
            edit.blockSignals(True)
            edit.setKeySequence(QKeySequence(keys[aid]))
            edit.blockSignals(False)

    def _changed(self, action: str) -> None:
        key = self.edits[action].keySequence().toString()
        keys = load(self.page)
        if key == keys[action]:
            return
        if used := conflict(self.page, action, key):
            self._show()
            QMessageBox.warning(self, "Shortcut in use", f"{key} is already used by: {used}")
            return
        save(self.page, {**keys, action: key})

    def _reset(self) -> None:
        save(self.page, {aid: default for aid, _, default in PAGES[self.page]})
        self._show()
