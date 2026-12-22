"""Index files you already downloaded by hand so Goblin does not fetch them again.

Files must be named the way Goblin names its own downloads:   <item id> - <name>.<ext>
(e.g. "123456 - holiday.zip"). The id is matched against item ids in the database.
Partial downloads, empty files and files that do not follow the pattern are ignored (and counted in the report).
"""

import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

NAME_RE = re.compile(r"^(?P<id>\S+) - (?P<name>.+)$")
PARTIAL_SUFFIXES = (".part", ".crdownload", ".tmp", ".download", ".partial", ".opdownload", ".aria2", ".!qb")
NOISE = {"thumbs.db", "desktop.ini", ".ds_store"}


@dataclass
class Folder:
    path: str
    source: str | None
    exists: bool
    files: int = 0


@dataclass
class ScanReport:
    rows: list[tuple] = field(default_factory=list)   # (path, item_id, source, name, size, mtime)
    folders: list[Folder] = field(default_factory=list)
    unmatched: int = 0                                  # files that do not look like "<id> - <name>"
    partial: int = 0                                    # *.part, *.crdownload ...
    empty: int = 0                                      # zero-byte files
    samples: list[str] = field(default_factory=list)    # a few unmatched names, to help fix the naming

    @property
    def files(self) -> int:
        return len(self.rows)


def parse_local_dirs(entries: Iterable[str], known_sources: Iterable[str], root: Path) -> list[tuple[str | None, Path]]:
    """Lines like  D:\\archive   or   my_source=D:\\archive  (a source prefix limits that folder to one source's ids,
    which avoids clashes if two sites ever use the same item id). Blank lines and #comments are ignored."""
    known, out, seen = set(known_sources), [], set()
    for raw in entries:
        line = str(raw).strip()
        if not line or line.startswith("#"):
            continue
        source = None
        head, eq, tail = line.partition("=")
        if eq and head.strip() in known:
            source, line = head.strip(), tail.strip()
        line = line.strip().strip("\"'")
        path = Path(os.path.expandvars(line)).expanduser()
        path = path if path.is_absolute() else root / path
        if (source, str(path)) not in seen:
            seen.add((source, str(path)))
            out.append((source, path))
    return out


def scan_local(dirs: Iterable[tuple[str | None, Path]]) -> ScanReport:
    rep = ScanReport()
    rows: dict[str, tuple] = {}  # de-duplicates files reachable through overlapping folders
    for source, folder in dirs:
        info = Folder(str(folder), source, folder.is_dir())
        rep.folders.append(info)
        if not info.exists:
            continue
        for dirpath, _dirnames, names in os.walk(folder):
            for name in names:
                low = name.lower()
                if low in NOISE or low.startswith("."):
                    continue
                if low.endswith(PARTIAL_SUFFIXES):
                    rep.partial += 1
                    continue
                m = NAME_RE.match(name)
                if not m:
                    rep.unmatched += 1
                    if len(rep.samples) < 5:
                        rep.samples.append(name)
                    continue
                full = os.path.join(dirpath, name)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                if st.st_size == 0:
                    rep.empty += 1
                    continue
                key = os.path.normcase(os.path.abspath(full))
                if key not in rows:
                    rows[key] = (full, m["id"], source, m["name"], st.st_size, st.st_mtime)
                    info.files += 1
    rep.rows = list(rows.values())
    return rep


def refresh_local_index(settings, source_ids: Iterable[str], store) -> ScanReport:
    """Scan the configured folders and replace the index table (it always mirrors the folders as they are now).
    Replacing the index also sets matching items to status 'on_disk' (and puts items whose file is gone back)."""
    rep = scan_local(parse_local_dirs(settings.local_dirs, source_ids, settings.root))
    store.replace_local_files(rep.rows)
    return rep


def describe_report(rep: ScanReport, summary: dict) -> str:
    lines = [f"Indexed {rep.files} file(s) from {sum(1 for f in rep.folders if f.exists)} folder(s); "
             f"{summary['items_matched']} match items in the database, {summary['items_on_disk']} marked on_disk "
             f"({summary['items_new_skipped']} item(s) and {summary['links_skipped']} pending link(s) are skipped while the skip option is on)."]
    lines += [f"  {f.path}" + (f"  [{f.source}]" if f.source else "") + (f": {f.files} file(s)" if f.exists else ": NOT FOUND")
              for f in rep.folders]
    if rep.unmatched:
        lines.append(f"  {rep.unmatched} file(s) ignored: not named '<id> - <name>' (e.g. {', '.join(rep.samples)})")
    if rep.partial:
        lines.append(f"  {rep.partial} partial download(s) ignored")
    if rep.empty:
        lines.append(f"  {rep.empty} empty file(s) ignored")
    return "\n".join(lines)
