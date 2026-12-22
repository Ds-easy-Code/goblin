"""The contract between a package and whatever runs it (its own window, or the monolith).

A package exposes one ``Plugin`` (registered under the ``goblin.plugins`` entry-point group in its
pyproject.toml). Everything heavy sits behind factories, so importing a plugin costs nothing.
Qt-free on purpose: the types are only named, never imported, here.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PySide6.QtWidgets import QWidget


class JobContext:
    """What a running job can do. Safe to call from the job's worker thread."""

    def __init__(self, on_status: Callable[[str], None] = lambda text: None):
        self.cancel = threading.Event()
        self.progress: Callable[[], tuple[int, int]] | None = None
        self._on_status = on_status
        self._hooks: list[Callable[[], None]] = []
        self._lock = threading.Lock()

    def status(self, text: str) -> None:
        self._on_status(text)

    def progress_from(self, source: Callable[[], tuple[int, int]]) -> None:
        """Let the monitor poll (done, total) from the job's own counters."""
        self.progress = source

    def on_cancel(self, hook: Callable[[], None]) -> None:
        """Call hook when a stop is requested (immediately if it already was)."""
        with self._lock:
            if not self.cancel.is_set():
                self._hooks.append(hook)
                return
        hook()

    def request_cancel(self) -> None:
        with self._lock:
            self.cancel.set()
            hooks, self._hooks = self._hooks, []
        for hook in hooks:
            hook()


@dataclass(frozen=True)
class Job:
    """Background work a package offers. ``run`` returns the final message shown in the monitor."""

    id: str  # "<package>.<name>", unique across packages
    label: str
    run: Callable[[JobContext], str | None]


@dataclass(frozen=True)
class Plugin:
    id: str
    label: str
    page: Callable[[], QWidget]  # builds the main page
    icon: str = ""  # a QStyle.StandardPixmap name, e.g. "SP_MediaPlay"
    order: int = 100  # position in the monolith's navigation
    settings: Callable[[], QWidget] | None = None  # builds this package's Settings tab
    jobs: tuple[Job, ...] = ()
