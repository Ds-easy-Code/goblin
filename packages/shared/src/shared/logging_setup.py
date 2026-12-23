"""Application-wide file logging.

Logs go to ``data/logs/goblin.log`` inside the project repository (rotating, 3 backups).
The folder is ``GOBLIN_LOG_DIR`` from .env (default ``data/logs``), created on first use and
gitignored. Whether anything is written and at which level is controlled by Settings > Logging, stored in the project ``.env`` as
``GOBLIN_LOGGING_ENABLED`` and ``GOBLIN_LOG_LEVEL``. This is application-wide: every
module logger propagates to the same root handler.

Keep this module import-safe without Qt: worker processes may import it.
"""

import logging
import logging.handlers
import os
import re
import sys
from pathlib import Path

from shared import config
from shared.paths import LOG_DIR as DEFAULT_LOG_DIR
from shared.paths import ROOT

# Inside the repo (gitignored) unless .env points elsewhere; the pipeline logs to the same folder.
LOG_DIR = Path(config.get("GOBLIN_LOG_DIR") or DEFAULT_LOG_DIR)
if not LOG_DIR.is_absolute():
    LOG_DIR = ROOT / LOG_DIR
_app = "goblin"  # the monolith; a package run on its own logs to <id>.log so processes never share a file
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"
_handler: logging.handlers.RotatingFileHandler | None = None


def is_enabled() -> bool:
    """Logging is on unless the user explicitly turned it off in .env."""
    return config.get_flag("GOBLIN_LOGGING_ENABLED", True)


def get_level() -> str:
    """The app-wide log level from .env."""
    level = config.get("GOBLIN_LOG_LEVEL", "INFO").upper()
    return level if level in LOG_LEVELS else "INFO"


def _ensure_handler() -> logging.handlers.RotatingFileHandler:
    global _handler
    if _handler is None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        _handler = logging.handlers.RotatingFileHandler(
            LOG_DIR / f"{_app}.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8"
        )
        _handler.setFormatter(logging.Formatter(_FORMAT))
    return _handler


def _attach() -> None:
    root = logging.getLogger()
    handler = _ensure_handler()
    if handler not in root.handlers:
        root.addHandler(handler)


def _detach() -> None:
    root = logging.getLogger()
    if _handler is not None and _handler in root.handlers:
        root.removeHandler(_handler)


def set_level(level: str | int) -> None:
    """Change the root log level immediately (without persisting it)."""
    logging.getLogger().setLevel(level.upper() if isinstance(level, str) else level)


def set_log_level(level: str) -> None:
    """Persist the app-wide level to .env and apply it immediately."""
    config.set("GOBLIN_LOG_LEVEL", level)
    set_level(level)


def setup_logging(level: str | int | None = None) -> None:
    """Install the shared file handler once, if logging is enabled."""
    set_level(get_level() if level is None else level)
    # Playwright logs every protocol message at DEBUG; at app DEBUG level that
    # would drown the goblin.* lines the user actually wants to read.
    for noisy in ("playwright", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.INFO)
    if is_enabled():
        _attach()


def set_app(name: str) -> None:
    """Name this process's log files (call before setup_logging / capture_console)."""
    global _app
    _app = name


def capture_console() -> None:
    """Send the GUI's terminal output, including native Qt/FFmpeg messages, to logs/console.log.

    Qt and FFmpeg write straight to the process's stdout/stderr, bypassing ``logging``,
    so the streams themselves are redirected. Output is discarded if logging is off.
    """
    target = os.devnull
    if is_enabled():
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        path = LOG_DIR / ("console.log" if _app == "goblin" else f"{_app}-console.log")
        try:
            if path.exists() and path.stat().st_size > 1_000_000:  # keep one older copy
                path.replace(path.with_suffix(".log.1"))
        except OSError:  # Windows: another process still has it open; keep appending
            pass
        target = path
    os.environ.setdefault("QT_LOGGING_RULES", "qt.text.font.db=false;qt.gui.icc=false")  # harmless Qt chatter
    os.environ["QT_FORCE_STDERR_LOGGING"] = "1"  # Qt would otherwise skip stderr without a console
    with open(target, "a", encoding="utf-8") as out:
        os.dup2(out.fileno(), 1)
        os.dup2(out.fileno(), 2)
    if sys.platform == "win32":  # native code may use the Win32 handles rather than fd 1/2
        import ctypes
        import msvcrt

        for std_id, fd in ((-11, 1), (-12, 2)):
            ctypes.windll.kernel32.SetStdHandle(std_id, ctypes.c_void_p(msvcrt.get_osfhandle(fd)))
    sys.stdout = open(1, "w", encoding="utf-8", errors="replace", buffering=1, closefd=False)
    sys.stderr = open(2, "w", encoding="utf-8", errors="replace", buffering=1, closefd=False)


def clear_logs() -> tuple[int, int]:
    """Empty the current logs, delete old copies and failure captures. Returns (cleared, skipped).

    Current ``*.log`` files are truncated, not deleted, because a running handler holds them open.
    """
    cleared = skipped = 0
    for path in [*LOG_DIR.glob("*.log*"), *LOG_DIR.glob("failures/**/*")]:
        if not path.is_file() or path.is_symlink():
            continue
        try:
            if path.suffix == ".log" and path.parent == LOG_DIR:
                os.truncate(path, 0)
            elif path.parent != LOG_DIR or re.search(r"\.log\.\d+$", path.name):
                path.unlink()
            else:
                continue
            cleared += 1
        except OSError:  # Windows: another process still has it open
            skipped += 1
    return cleared, skipped


def set_enabled(enabled: bool) -> None:
    """Persist the Settings toggle to .env and apply it immediately."""
    config.set_flag("GOBLIN_LOGGING_ENABLED", bool(enabled))
    if enabled:
        _attach()
    else:
        _detach()
