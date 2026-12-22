"""Everything that isn't GUI: safe indexing of ZIPs / media files, save and move.

The ZIP is never extracted or loaded whole: `audit_zip` checks the central directory,
worker processes (thumbs.py) build tiny JPEG thumbnails straight from the archive, and
originals are re-read from disk on demand through `Item.open()`.
"""

import logging
import os
import shutil
import subprocess
import time
import zipfile
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath, PureWindowsPath

from pathvalidate import sanitize_filename

from .thumbs import looks_like_video, make_thumbs

log = logging.getLogger("goblin.player.archive")

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".jfif", ".webp", ".gif", ".bmp", ".tif", ".tiff")
VIDEO_EXTS = (".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v")
MB = 1024 * 1024
# Safety limits (edit here).
MAX_ENTRIES, MAX_TOTAL, MAX_VIDEO, MAX_IMAGE, MAX_RATIO = 5000, 2048 * MB, 500 * MB, 64 * MB, 100
BATCH, STALL_SECONDS = 8, 60


class UnsafeArchive(Exception):
    """The whole archive is refused (too many entries / total size bomb)."""


def kind_of(name: str) -> str | None:
    lower = name.lower()
    return "image" if lower.endswith(IMAGE_EXTS) else "video" if lower.endswith(VIDEO_EXTS) else None


def _date(ts: datetime | tuple | None) -> str:
    try:
        return (datetime(*ts) if isinstance(ts, tuple) else ts).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return "-"


@dataclass(eq=False)
class Item:
    """One image/video. Holds a tiny JPEG thumbnail and WHERE the original is -- not its bytes."""
    name: str                 # display name (printable characters only)
    kind: str                 # "image" | "video"
    size: int
    date: str
    source: Path              # the .zip, or the file itself
    entry: int | None         # index inside the zip; None for a plain file
    thumb: bytes | None = None  # JPEG; None -> the UI shows a placeholder

    @contextmanager
    def open(self):
        """Open the original bytes. Entries are opened by audited index (never by name)."""
        if self.entry is None:
            with open(self.source, "rb") as f:
                yield f
            return
        with zipfile.ZipFile(self.source) as zf:
            info = zf.infolist()[self.entry]
            if info.file_size != self.size:
                raise ValueError(f"'{self.source.name}' changed on disk since it was opened")
            with zf.open(info) as f:
                yield f

    def read(self, limit: int) -> bytes:
        with self.open() as f:
            data = f.read(limit + 1)
        if len(data) > limit:
            raise ValueError(f"'{self.name}' is larger than {limit // MB} MB")
        return data


def _reject_reason(info: zipfile.ZipInfo, kind: str, dupes: Counter) -> str | None:
    w = PureWindowsPath(info.filename)  # understands both / and \ separators
    if w.anchor or ".." in w.parts:
        return "unsafe path"
    if dupes[info.filename] > 1:
        return "duplicate name (ambiguous)"
    if (info.external_attr >> 16) & 0o170000 == 0o120000:
        return "symlink"
    if info.flag_bits & 1:
        return "password-protected"
    if info.file_size > (MAX_IMAGE if kind == "image" else MAX_VIDEO):
        return "too large"
    if info.file_size > MB and info.file_size / max(info.compress_size, 1) > MAX_RATIO:
        return "suspicious compression ratio"
    return None


def audit_zip(zf: zipfile.ZipFile, path: Path) -> tuple[list[Item], list[str]]:
    """Check the central directory (no decompression). Only media entries are audited,
    so big non-media files can't cause false alarms. Returns (items, skip notes)."""
    infos = zf.infolist()
    if len(infos) > MAX_ENTRIES:
        raise UnsafeArchive(f"Archive has {len(infos)} entries (limit {MAX_ENTRIES}).")
    dupes = Counter(i.filename for i in infos)
    items, notes, total = [], [], 0
    for idx, info in enumerate(infos):
        kind = kind_of(info.filename)
        if info.is_dir() or kind is None:
            continue
        name = "".join(c for c in info.filename if c.isprintable())  # drops control / bidi-override chars
        if reason := _reject_reason(info, kind, dupes):
            notes.append(f"Skipped '{name}': {reason}")
            log.warning("Skipped %r: %s", info.filename, reason)
            continue
        total += info.file_size
        if total > MAX_TOTAL:
            raise UnsafeArchive(f"Archive expands past {MAX_TOTAL // MB} MB -- refusing it.")
        items.append(Item(name, kind, info.file_size, _date(info.date_time), path, idx))
    return items, notes


class Ingest:
    """Index one file. Thumbnails are decoded by worker processes; call poll() from a timer."""

    def __init__(self, pool, path: Path):
        self.path, self.notes, self.errors, self.items = path, [], [], []
        self.stalled = False
        if path.suffix.lower() == ".zip":
            with zipfile.ZipFile(path) as zf:
                entries, self.notes = audit_zip(zf, path)
        else:
            entries = [self._direct(path)]
        self.total = len(entries)
        self._pending = [
            (b, pool.apply_async(make_thumbs, (str(path), [(e.entry, e.kind) for e in b])))
            for b in (entries[i:i + BATCH] for i in range(0, len(entries), BATCH))
        ]
        self._progress_at = time.monotonic()

    @staticmethod
    def _direct(path: Path) -> Item:
        kind, st = kind_of(path.name), path.stat()
        if kind is None:
            raise ValueError(f"Unsupported file type: {path.name}")
        if st.st_size > (MAX_IMAGE if kind == "image" else MAX_VIDEO):
            raise ValueError(f"'{path.name}' is too large (limit {(MAX_IMAGE if kind == 'image' else MAX_VIDEO) // MB} MB)")
        return Item(path.name, kind, st.st_size, _date(datetime.fromtimestamp(st.st_mtime)), path, None)

    @property
    def done(self) -> int:
        return self.total - sum(len(b) for b, _ in self._pending)

    def poll(self) -> bool:
        """Collect finished batches. True when everything is finished (or gave up)."""
        before, still = len(self._pending), []
        for batch, res in self._pending:
            if res.ready():
                self._collect(batch, res)
            else:
                still.append((batch, res))
        self._pending = still
        if len(still) < before:
            self._progress_at = time.monotonic()
        elif still and time.monotonic() - self._progress_at > STALL_SECONDS:
            self.stalled = True  # a worker hung or died: caller should recycle the pool
            log.error("Thumbnail workers stalled; giving up on %d batch(es)", len(still))
            for batch, _ in still:
                self._collect(batch, None)
            self._pending = []
        if not self._pending:
            self.items.sort(key=lambda i: -1 if i.entry is None else i.entry)
        return not self._pending

    def _collect(self, batch: list[Item], res) -> None:
        try:
            results = res.get(0) if res is not None else None
        except Exception as e:
            log.warning("Thumbnail batch failed: %s", e)
            results = None
        for k, item in enumerate(batch):
            thumb, err = results[k] if results else (None, "decoder failed or timed out")
            if thumb is None and item.kind == "image":
                self.errors.append(f"Failed to read '{item.name}': {err}")
                log.warning("Image '%s' failed: %s", item.name, err)
                continue
            if thumb is None:
                log.info("No thumbnail for video '%s' (%s) -- placeholder", item.name, err)
            item.thumb = thumb
            self.items.append(item)


def clamscan(path: Path) -> str | None:
    """Scan with ClamAV if installed. Returns the threat text, or None (clean / not available)."""
    exe = shutil.which("clamdscan") or shutil.which("clamscan")
    if not exe:
        return None
    r = subprocess.run([exe, "--no-summary", str(path)], capture_output=True, text=True, timeout=900)
    return r.stdout.strip() or "threat detected" if r.returncode == 1 else None


def _safe_name(name: str) -> str:
    """Flat, universally valid destination filename for an item or source file."""
    base = PurePosixPath(name.replace("\\", "/")).name
    return sanitize_filename(base, platform="universal") or "goblin_export"


def save_item(item: Item, dest_dir: Path, overwrite: bool = False) -> Path:
    """Stream an item's original bytes into dest_dir under a safe, flat filename."""
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / _safe_name(item.name)
    if dest.exists() and not overwrite:
        raise FileExistsError(dest.name)
    tmp = dest.with_name(dest.name + ".part")
    try:
        with item.open() as src, open(tmp, "wb") as out:
            shutil.copyfileobj(src, out)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    log.info("Saved '%s' -> %s", item.name, dest)
    return dest


def move_file(src: Path, dest_dir: Path, overwrite: bool = False) -> Path:
    """Move a whole opened file into dest_dir (shutil.move also handles other drives)."""
    src, dest_dir = Path(src), Path(dest_dir)
    dest = dest_dir / _safe_name(src.name)
    if src.resolve() == dest.resolve():
        raise ValueError(f"'{src.name}' is already in '{dest_dir}'")
    if dest.exists() and not overwrite:
        raise FileExistsError(dest.name)
    shutil.move(src, dest)
    log.info("Moved %s -> %s", src, dest)
    return dest


def delete_file(src: Path, trash_dir: Path) -> Path:
    """"Delete" a file by moving it into trash_dir. Never overwrites what is already there."""
    src, trash_dir = Path(src), Path(trash_dir)
    trash_dir.mkdir(parents=True, exist_ok=True)
    if src.resolve().parent == trash_dir.resolve():
        raise ValueError(f"'{src.name}' is already in the delete folder")
    dest, n = trash_dir / _safe_name(src.name), 1
    stem, suffix = dest.stem, dest.suffix
    while dest.exists():
        dest = trash_dir / f"{stem} ({n}){suffix}"
        n += 1
    shutil.move(src, dest)
    log.info("Deleted %s -> %s", src, dest)
    return dest


__all__ = ["delete_file", "Item", "Ingest", "UnsafeArchive", "audit_zip", "clamscan", "move_file", "save_item",
           "looks_like_video", "IMAGE_EXTS", "VIDEO_EXTS", "MAX_IMAGE", "MAX_VIDEO"]
