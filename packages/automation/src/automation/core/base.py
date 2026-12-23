"""Shared plumbing: errors, .env settings, JSON config, logging, models, SQLite store."""

import importlib
import json
import logging
import os
import re
import sqlite3
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import MISSING, dataclass, field, fields
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dotenv import load_dotenv

from shared.paths import ROOT


# ---- errors -----------------------------------------------------------------------
class GoblinError(Exception): ...
class ConfigError(GoblinError): ...
class FetchError(GoblinError): ...
class NotFoundError(FetchError): """Permanent (404/410); never retried."""
class DownloadError(GoblinError): ...

MAX_ITEMS = 5000
DESKTOP_SOURCES = "config/local/desktop_sources.json"


@dataclass(frozen=True)
class ItemSpec:
    """How much of a source's listing to take. Listings are newest-first.
    window mode:  items start..stop by position in the listing   (50 -> 1..50, 51-100 -> 51..100)
    new_only:     the first `count` items that are NOT in the database yet (new:50)"""
    start: int = 1
    stop: int = 25
    new_only: bool = False

    @property
    def count(self) -> int:
        return self.stop - self.start + 1

    def __str__(self) -> str:
        if self.new_only:
            return f"{self.count} new item(s)"
        return f"first {self.stop} item(s)" if self.start == 1 else f"items {self.start}-{self.stop}"


def parse_items(spec) -> ItemSpec:
    """'50' -> first 50 items | '51-100' -> items 51..100 | 'new:50' -> 50 items not yet in the database."""
    if isinstance(spec, ItemSpec):
        return spec
    text = str(spec).strip().lower().replace(" ", "")
    new = text.startswith("new:")
    body = text[4:] if new else text
    try:
        if body.isdigit():
            lo, hi = 1, int(body)
        elif not new and "-" in body:
            a, _, b = body.partition("-")
            lo, hi = int(a), int(b)
        else:
            raise ValueError
    except ValueError:
        raise ConfigError(f"Bad item spec {spec!r}. Use 50 (first 50 items), 51-100 (items 51 to 100) "
                          f"or new:50 (50 items not in the database yet)") from None
    if lo < 1 or hi < 1:
        raise ConfigError(f"Item numbers start at 1 (got {spec!r})")
    if hi < lo:
        raise ConfigError(f"Backwards item range {spec!r}; write it as {hi}-{lo}")
    if hi > MAX_ITEMS:
        raise ConfigError(f"At most {MAX_ITEMS} items per run (got {spec!r})")
    return ItemSpec(lo, hi, new)



# ---- extension-point loading ------------------------------------------------------
_LEGACY_MODULES = {
    "core": "automation.core.base", "sources": "automation.core.sources", "hosts": "automation.core.hosts",
    "goblin.pipeline.core": "automation.core.base",  # renamed: core.py is now base.py
}


def load_object(path: str) -> Any:
    mod, _, attr = path.partition(":")
    if not mod or not attr:
        raise ConfigError(f"Extension point {path!r} must look like 'module:Name'")
    mod = _LEGACY_MODULES.get(mod, mod)  # values written by older versions of the .env
    if mod.startswith("goblin.pipeline."):
        mod = "automation.core." + mod.removeprefix("goblin.pipeline.")
    try:
        return getattr(importlib.import_module(mod), attr)
    except (ImportError, AttributeError) as exc:
        raise ConfigError(f"Cannot load {path!r}: {exc}") from exc


def parse_pairs(raw: str) -> dict[str, str]:
    out = {}
    for chunk in filter(None, (c.strip() for c in raw.split(","))):
        k, sep, v = chunk.partition("=")
        if not (sep and k.strip() and v.strip()):
            raise ConfigError(f"Expected name=value, got {chunk!r}")
        out[k.strip()] = v.strip()
    return out


# ---- settings (.env) ----------------------------------------------------------------
_bool = lambda v: v.strip().lower() in {"1", "true", "yes", "on"}
_CASTS = {
    bool: _bool, int: int, float: float, str: str, dict: parse_pairs,
    tuple: lambda v: tuple(x.strip() for x in v.split(",") if x.strip()),
}


@dataclass(frozen=True)
class Settings:
    """Field name -> env var GOBLIN_<NAME>. Type of the default drives parsing."""
    root: Path = Path(".")
    db_path: str = "data/outputs/automation/goblin.db"
    download_dir: str = "data/outputs/automation/downloads"
    cache_dir: str = "data/outputs/automation/cache"
    log_dir: str = "data/logs"
    sources_file: str = "config/sources.json"
    hosts_file: str = "config/hosts.json"
    log_level: str = "INFO"
    log_console: bool = False
    store: str = "automation.core.base:SqliteStore"
    fetcher: str = "automation.core.sources:CurlFetcher"
    extractors: dict = field(default_factory=lambda: {"forum": "automation.core.sources:ForumExtractor"})
    downloaders: dict = field(default_factory=lambda: {
        "playwright_clicks": "automation.core.hosts:PlaywrightClicksDownloader",
        "direct_http": "automation.core.hosts:DirectHttpDownloader",
        "generic_browser": "automation.core.generic_browser:GenericBrowserDownloader"})
    http_impersonate: tuple = ("chrome", "edge101", "safari17_0")
    http_min_delay: float = 3.0
    http_max_delay: float = 8.0
    http_max_retries: int = 4
    http_backoff_base: float = 5.0
    http_timeout: float = 30.0
    http_refresh: bool = False
    links_workers: int = 1   # parallel item-page fetches; each worker has its own session + pacing
    dl_workers: int = 3
    dl_headless: bool = True
    dl_max_attempts: int = 3
    default_items: int = 25   # items per source when none is requested (a listing page is usually ~25)
    max_scan_pages: int = 50  # safety cap: never walk more listing pages than this for one source per run
    skip_local: bool = False  # True: skip items whose "<id> - <name>" file already exists in local_dirs
    local_dirs: tuple = ()    # folders to scan (comma separated in .env); "source=folder" limits a folder to one source
    max_links: int = 0        # cap on links per Collect/Download step; 0 = no cap
    selected_sources: tuple = ()   # source ids ticked in the UI; empty = every enabled source
    source_items: dict = field(default_factory=dict)   # per-source item spec, "src=50,other=new:20"; blank = default_items

    @property
    def source_files(self) -> tuple[Path, ...]:
        """The configured sources, plus URLs added in the desktop app. The shipped example
        is left out once there are desktop URLs."""
        extra = self.root / DESKTOP_SOURCES
        if not extra.is_file():
            return (self.sources_file,)
        if self.sources_file in (extra, self.root / "config/sources.json"):
            return (extra,)
        return (self.sources_file, extra)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, root: Path | None = None) -> "Settings":
        if env is None:
            root = root or ROOT
            load_dotenv(Path(root) / ".env", override=True)  # also feeds ${VAR} in JSON configs
            env = os.environ
        base = Path(root or Path.cwd()).resolve()
        kw: dict[str, Any] = {"root": base}
        try:
            for f in fields(cls):
                if f.name == "root":
                    continue
                default = f.default if f.default is not MISSING else f.default_factory()
                raw = env.get("GOBLIN_" + f.name.upper())
                val = _CASTS[type(default)](raw) if raw is not None else default
                if f.name in ("extractors", "downloaders"):
                    val = {**default, **val}
                if f.name.endswith(("_path", "_dir", "_file")):
                    val = Path(val) if Path(val).is_absolute() else base / val
                kw[f.name] = val
        except ValueError as exc:
            raise ConfigError(f"Invalid .env value: {exc}") from exc
        if not kw["http_impersonate"]:
            raise ConfigError("GOBLIN_HTTP_IMPERSONATE needs at least one profile")
        return cls(**kw)


# ---- logging ------------------------------------------------------------------------
_logger = logging.getLogger("goblin.pipeline")
_logger.addHandler(logging.NullHandler())


def configure_logging(s: Settings) -> None:
    for h in list(_logger.handlers):
        _logger.removeHandler(h)
        h.close()
    s.log_dir.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        RotatingFileHandler(s.log_dir / "pipeline.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")]
    if s.log_console:
        handlers.append(logging.StreamHandler())
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    for h in handlers:
        h.setFormatter(fmt)
        _logger.addHandler(h)
    _logger.setLevel(getattr(logging, s.log_level, logging.INFO))
    _logger.propagate = False


def log(message: str, level: str = "INFO") -> None:
    _logger.log(getattr(logging, level.upper(), logging.INFO), message)


# ---- JSON config ----------------------------------------------------------------------
@dataclass(frozen=True)
class SourceConfig:
    id: str
    extractor: str
    listing_url: str
    headers: dict = field(default_factory=dict)
    enabled: bool = True
    raw: dict = field(default_factory=dict)  # whole JSON block, for the extractor


@dataclass(frozen=True)
class HostConfig:
    key: str
    match: tuple
    downloader: str
    max_concurrency: int = 2
    options: dict = field(default_factory=dict)
    priority: int = 100  # lower = preferred; an item only uses its best-priority host that has a link


class HostRegistry:
    def __init__(self, hosts: dict[str, HostConfig]) -> None:
        self._h = hosts

    def get(self, key: str | None) -> HostConfig | None:
        return self._h.get(key) if key else None

    def items(self):
        return self._h.items()

    def resolve(self, url: str) -> HostConfig | None:
        netloc = urlparse(url).netloc.lower()
        named = next((h for h in self._h.values() if any(m != "*" and m in netloc for m in h.match)), None)
        return named or next((h for h in self._h.values() if "*" in h.match), None)


def _expand(v: Any) -> Any:  # ${VAR} in any JSON string -> secrets/cookies can live in .env
    if isinstance(v, str):
        return os.path.expandvars(v)
    if isinstance(v, list):
        return [_expand(x) for x in v]
    if isinstance(v, dict):
        return {k: _expand(x) for k, x in v.items()}
    return v


def _deep_merge(base: dict, over: dict) -> dict:
    """over wins; nested objects are merged key by key, everything else (lists, scalars) is replaced."""
    out = dict(base)
    for k, v in over.items():
        out[k] = _deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def _load_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"Config not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path}: invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: top level must be a JSON object")
    return data


def _gather(path: Path, seen: list | None = None) -> list[tuple[Path, dict]]:
    """Every config file that makes up one config: `path` may be a file or a folder of *.json files, and a
    file may pull in more with  "include": ["sites/*.json"]  (globs relative to the including file)."""
    seen = [] if seen is None else seen
    if path.is_dir():
        for f in sorted(path.glob("*.json")):
            _gather(f, seen)
        return seen
    path = path.resolve()
    if any(path == p for p, _ in seen):
        return seen
    data = _load_json(path)
    seen.append((path, data))
    includes = data.get("include") or []
    if not isinstance(includes, list):
        raise ConfigError(f"{path}: 'include' must be a list of file patterns")
    for pattern in includes:
        try:
            matches = sorted(path.parent.glob(str(pattern)))
        except (NotImplementedError, ValueError) as exc:
            raise ConfigError(f"{path}: bad include pattern {pattern!r} (use paths relative to this file)") from exc
        if not matches and not any(ch in str(pattern) for ch in "*?["):
            raise ConfigError(f"{path}: included file not found: {pattern}")
        for f in matches:
            _gather(f, seen)
    return seen


def _apply_profiles(kind: str, entries: dict, profiles: dict) -> dict:
    """An entry (source/host) may say  "profile": "name"  to start from a reusable template and override
    only what differs. Profiles can build on other profiles."""
    def flat(label: str, body, chain: list[str]) -> dict:
        if not isinstance(body, dict):
            raise ConfigError(f"{kind} {label!r} must be a JSON object")
        ref, rest = body.get("profile"), {k: v for k, v in body.items() if k != "profile"}
        if ref is None:
            return rest
        if ref in chain:
            raise ConfigError(f"profile loop: {' -> '.join(chain + [ref])}")
        if ref not in profiles:
            raise ConfigError(f"{kind} {label!r}: unknown profile {ref!r} (defined: {', '.join(sorted(profiles)) or 'none'})")
        return _deep_merge(flat(ref, profiles[ref], chain + [ref]), rest)
    return {name: flat(name, body, []) for name, body in entries.items()}


def _read_config(paths: Sequence[Path], key: str) -> dict:
    """Merge `key` ('sources' or 'hosts') and 'profiles' from every file of the config, then resolve profiles."""
    sections: dict[str, dict] = {key: {}, "profiles": {}}
    origin: dict[tuple[str, str], Path] = {}
    seen: list = []
    for p in paths:
        _gather(p, seen)
    path = paths[0]
    for file, data in seen:
        for sect in sections:
            body = data.get(sect) or {}
            if not isinstance(body, dict):
                raise ConfigError(f"{file}: {sect!r} must be an object")
            for name, val in body.items():
                if name in sections[sect]:
                    raise ConfigError(f"{file}: {sect[:-1] if sect != 'profiles' else 'profile'} {name!r} is defined "
                                      f"twice (also in {origin[(sect, name)]})")
                sections[sect][name], origin[(sect, name)] = val, file
    if not sections[key]:
        raise ConfigError(f"{path}: expected non-empty object under {key!r}")
    return _expand(_apply_profiles(key[:-1], sections[key], sections["profiles"]))


def load_sources(path: Path, *more: Path) -> dict[str, SourceConfig]:
    out = {}
    for sid, b in _read_config((path, *more), "sources").items():
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", sid):   # used as a folder name
            raise ConfigError(f"{path}: source id {sid!r} may only contain letters, digits, '_', '-' and '.'")
        if "extractor" not in b or "listing_url" not in b:
            raise ConfigError(f"{path}: source {sid!r} needs 'extractor' and 'listing_url' "
                              f"(directly or through a 'profile')")
        headers = dict(b.get("headers", {}))
        if not any(h.lower() == "referer" for h in headers):  # a browser navigating inside the site sends it
            u = urlparse(b["listing_url"])
            if u.scheme and u.netloc:
                headers["Referer"] = f"{u.scheme}://{u.netloc}/"
        b["headers"] = headers
        out[sid] = SourceConfig(sid, b["extractor"], b["listing_url"], headers, b.get("enabled", True), b)
    return out


def load_hosts(path: Path) -> HostRegistry:
    out = {}
    for key, b in _read_config((path,), "hosts").items():
        if not b.get("match") or "downloader" not in b:
            raise ConfigError(f"{path}: host {key!r} needs 'match' and 'downloader'")
        try:
            prio = int(b.get("priority", 100))
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"{path}: host {key!r}: 'priority' must be an integer") from exc
        out[key] = HostConfig(key, tuple(m.lower() for m in b["match"]), b["downloader"],
                              max(1, int(b.get("max_concurrency", 2))), b.get("options", {}), prio)
    return HostRegistry(out)


# ---- models ---------------------------------------------------------------------------
@dataclass
class Item:
    source: str
    item_id: str
    title: str
    url: str
    author: str | None = None
    category: str | None = None
    posted_at: str | None = None
    status: str = "new"
    extra: dict = field(default_factory=dict)


@dataclass
class Link:
    id: int
    source: str
    item_id: str
    url: str
    host_key: str | None
    attempts: int = 0


@dataclass(frozen=True)
class DownloadJob:
    link_id: int
    source: str
    item_id: str
    url: str
    out_dir: Path
    prefix: str


# ---- store ------------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    source TEXT NOT NULL, item_id TEXT NOT NULL, title TEXT, author TEXT, category TEXT,
    url TEXT NOT NULL, posted_at TEXT,
    status TEXT NOT NULL DEFAULT 'new',            -- new | links_fetched | downloaded | on_disk
    extra TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (source, item_id));
CREATE INDEX IF NOT EXISTS ix_items_status ON items(source, status);
CREATE TABLE IF NOT EXISTS links (
    id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, item_id TEXT NOT NULL,
    url TEXT NOT NULL, host_key TEXT,
    status TEXT NOT NULL DEFAULT 'pending',        -- pending|downloading|done|failed|skipped|standby
    attempts INTEGER NOT NULL DEFAULT 0, saved_path TEXT, error TEXT,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (source, item_id, url),
    FOREIGN KEY (source, item_id) REFERENCES items(source, item_id) ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS ix_links_status ON links(status, host_key);
-- items seen by the most recent scrape: what the dashboard shows as the current run
CREATE TABLE IF NOT EXISTS last_run (source TEXT NOT NULL, item_id TEXT NOT NULL, PRIMARY KEY (source, item_id));
-- files you downloaded by hand ("<item id> - <name>.zip"); rebuilt by every scan, used only when "skip local" is on
CREATE TABLE IF NOT EXISTS local_files (
    path TEXT PRIMARY KEY, item_id TEXT NOT NULL, source TEXT, name TEXT, size INTEGER, mtime REAL);
CREATE INDEX IF NOT EXISTS ix_local_item ON local_files(item_id);
"""
# "this item/link has a matching file in the local index" (a folder mapped to a source only matches that source)
_LOCAL_MATCH = ("EXISTS (SELECT 1 FROM local_files f WHERE f.item_id={t}.item_id "
                "AND (f.source IS NULL OR f.source={t}.source))")
_LINK_COLS = "id, source, item_id, url, host_key, attempts"
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class SqliteStore:
    """One short-lived connection per call => safe from any thread."""

    def __init__(self, s: Settings) -> None:
        self.path = s.db_path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(SCHEMA)
        self.sync_item_statuses()  # backfill DBs created before items could become 'downloaded'

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        try:
            yield c
            c.commit()
        except BaseException:
            c.rollback()
            raise
        finally:
            c.close()

    # An item is 'downloaded' once it has at least one downloadable link and every downloadable
    # (non-skipped) link is 'done'; otherwise it is 'links_fetched'. 'new' items are never touched.
    _SYNC_SQL = (
        "UPDATE items SET updated_at=CURRENT_TIMESTAMP, status = CASE WHEN "
        "EXISTS (SELECT 1 FROM links l WHERE l.source=items.source AND l.item_id=items.item_id "
        "AND l.status NOT IN ('skipped','standby')) "
        "AND NOT EXISTS (SELECT 1 FROM links l WHERE l.source=items.source AND l.item_id=items.item_id "
        "AND l.status NOT IN ('skipped','standby','done')) THEN 'downloaded' ELSE 'links_fetched' END "
        "WHERE status IN ('links_fetched','downloaded')")

    def sync_item_statuses(self, link_id: int | None = None) -> int:
        """Recompute item status from its links (all items, or just the item owning link_id)."""
        sql, args = self._SYNC_SQL, ()
        if link_id is not None:
            sql += " AND (source,item_id) IN (SELECT source,item_id FROM links WHERE id=?)"
            args = (link_id,)
        return self._exec(sql, args)

    def _exec(self, sql: str, args: Sequence = ()) -> int:
        with self._conn() as c:
            return c.execute(sql, args).rowcount

    _IN_RUN = "EXISTS (SELECT 1 FROM last_run r WHERE r.source={t}.source AND r.item_id={t}.item_id)"

    def start_run(self) -> None:
        self._exec("DELETE FROM last_run")

    def upsert_items(self, items: Iterable[Item]) -> int:
        rows = [(i.source, i.item_id, i.title, i.author, i.category, i.url, i.posted_at,
                 json.dumps(i.extra) if i.extra else None) for i in items]
        with self._conn() as c:  # status untouched on conflict: re-scrape never resets progress
            c.executemany(
                "INSERT INTO items (source,item_id,title,author,category,url,posted_at,extra) "
                "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(source,item_id) DO UPDATE SET "
                "title=excluded.title, author=excluded.author, category=excluded.category, "
                "url=excluded.url, posted_at=excluded.posted_at, updated_at=CURRENT_TIMESTAMP", rows)
            c.executemany("INSERT OR IGNORE INTO last_run VALUES (?,?)", [r[:2] for r in rows])
        return len(rows)

    def items_needing_links(self, source: str, limit: int | None = None, skip_local: bool = False) -> list[Item]:
        if skip_local:  # already on disk: do not even fetch its page
            sql = "SELECT * FROM items WHERE source=? AND status='new' AND NOT " + _LOCAL_MATCH.format(t="items")
        else:           # "skip" is off: items marked on_disk are handled like new ones
            sql = "SELECT * FROM items WHERE source=? AND status IN ('new','on_disk')"
        sql, args = sql + " ORDER BY posted_at DESC", [source]
        if limit:
            sql, args = sql + " LIMIT ?", args + [limit]
        keys = ("source", "item_id", "title", "url", "author", "category", "posted_at", "status")
        with self._conn() as c:
            return [Item(**{k: r[k] or ("" if k == "title" else None) for k in keys}) for r in c.execute(sql, args)]

    def save_links(self, source: str, item_id: str, links: Sequence[tuple[str, str | None, str]],
                   item_status: str = "links_fetched") -> None:
        """links = (url, host_key, status); idempotent."""
        with self._conn() as c:
            c.executemany("INSERT OR IGNORE INTO links (source,item_id,url,host_key,status) VALUES (?,?,?,?,?)",
                          [(source, item_id, u, h, s) for u, h, s in links])
            c.execute("UPDATE items SET status=?, updated_at=CURRENT_TIMESTAMP WHERE source=? AND item_id=?",
                      (item_status, source, item_id))

    def skipped_links(self) -> list[Link]:
        with self._conn() as c:
            return [Link(**dict(r)) for r in
                    c.execute(f"SELECT {_LINK_COLS} FROM links WHERE status='skipped'")]

    def assign_host(self, link_id: int, host_key: str) -> None:
        self._exec("UPDATE links SET host_key=?, status='pending', updated_at=CURRENT_TIMESTAMP "
                   "WHERE id=? AND status='skipped'", (host_key, link_id))
        self.sync_item_statuses(link_id)  # a newly downloadable link un-completes its item

    def drop_unknown_hosts(self, known: Sequence[str]) -> int:
        """Links queued for a host that has left the config are skipped, not attempted."""
        return self._exec("UPDATE links SET status='skipped', host_key=NULL WHERE status IN ('pending','failed','standby') "
                          f"AND host_key NOT IN ({','.join('?' * len(known))})", list(known))

    def reset_stale(self) -> int:
        return self._exec("UPDATE links SET status='pending' WHERE status='downloading'")

    def reset_failed(self) -> int:
        return self._exec("UPDATE links SET status='pending', attempts=0 WHERE status='failed'")

    def claim_links(self, sources: Sequence[str] | None, max_attempts: int, limit: int | None = None,
                    link_ids: Sequence[int] | None = None, skip_local: bool = False) -> list[Link]:
        """Atomically flip eligible links to 'downloading' and return them."""
        sql = (f"SELECT {_LINK_COLS} FROM links WHERE host_key IS NOT NULL "
               "AND (status='pending' OR (status='failed' AND attempts<?))")
        args: list = [max_attempts]
        if sources:
            sql += f" AND source IN ({','.join('?' * len(sources))})"
            args += list(sources)
        if link_ids is not None:
            sql += f" AND id IN ({','.join('?' * len(link_ids))})"
            args += list(link_ids)
        elif skip_local:  # an explicit request for specific links (Retry / item Download) always wins
            sql += " AND NOT " + _LOCAL_MATCH.format(t="links")
        sql += " ORDER BY id" + (" LIMIT ?" if limit else "")
        args += [limit] if limit else []
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            rows = c.execute(sql, args).fetchall()
            c.executemany("UPDATE links SET status='downloading', attempts=attempts+1, error=NULL, "
                          "updated_at=CURRENT_TIMESTAMP WHERE id=?", [(r["id"],) for r in rows])
        return [Link(**{**dict(r), "attempts": r["attempts"] + 1}) for r in rows]

    def mark_link(self, link_id: int, status: str, saved_path: str | None = None, error: str | None = None) -> None:
        with self._conn() as c:  # one transaction: link and its item never disagree
            c.execute("UPDATE links SET status=?, saved_path=?, error=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                      (status, saved_path, (error or "")[:500] or None, link_id))
            c.execute(self._SYNC_SQL + " AND (source,item_id) IN (SELECT source,item_id FROM links WHERE id=?)",
                      (link_id,))

    def apply_priorities(self, rank: Mapping[str, int]) -> int:
        """Per item, only links of the best-ranked host present stay active; links of worse-ranked hosts wait
        as 'standby'. Idempotent; also restores standby links whose host is now the best (config changed).
        Links already downloading/done are never touched. rank: host_key -> priority (lower = preferred)."""
        unknown = 10**6
        with self._conn() as c:
            rows = c.execute("SELECT id, source, item_id, host_key, status FROM links "
                             "WHERE host_key IS NOT NULL AND status<>'skipped'").fetchall()
            best: dict[tuple, int] = {}
            for r in rows:
                k, rk = (r["source"], r["item_id"]), rank.get(r["host_key"], unknown)
                if rk < best.get(k, unknown + 1):
                    best[k] = rk
            demote, restore = [], []
            for r in rows:
                worse = rank.get(r["host_key"], unknown) > best[(r["source"], r["item_id"])]
                if worse and r["status"] in ("pending", "failed"):
                    demote.append((r["id"],))
                elif not worse and r["status"] == "standby":
                    restore.append((r["id"],))
            c.executemany("UPDATE links SET status='standby', updated_at=CURRENT_TIMESTAMP WHERE id=?", demote)
            c.executemany("UPDATE links SET status='pending', updated_at=CURRENT_TIMESTAMP WHERE id=?", restore)
        self.sync_item_statuses()
        return len(demote) + len(restore)

    def replace_local_files(self, rows: Sequence[tuple]) -> None:
        """rows = (path, item_id, source, name, size, mtime). One transaction: readers never see a half-built index,
        and item statuses follow the index: a file on disk => 'on_disk'; file gone => back to links_fetched / new."""
        with self._conn() as c:
            c.execute("DELETE FROM local_files")
            c.executemany("INSERT OR REPLACE INTO local_files VALUES (?,?,?,?,?,?)", rows)
            self._sync_on_disk(c)
        self.sync_item_statuses()  # a reverted item with every link done becomes 'downloaded' again

    @staticmethod
    def _sync_on_disk(c: sqlite3.Connection) -> int:
        n = c.execute("UPDATE items SET status='on_disk', updated_at=CURRENT_TIMESTAMP "
                      "WHERE status IN ('new','links_fetched') AND " + _LOCAL_MATCH.format(t="items")).rowcount
        n += c.execute("UPDATE items SET updated_at=CURRENT_TIMESTAMP, status=CASE WHEN EXISTS (SELECT 1 FROM links l "
                       "WHERE l.source=items.source AND l.item_id=items.item_id) THEN 'links_fetched' ELSE 'new' END "
                       "WHERE status='on_disk' AND NOT " + _LOCAL_MATCH.format(t="items")).rowcount
        return n

    def mark_on_disk(self) -> int:
        """Apply the current local index to item statuses (e.g. right after new items were scraped)."""
        with self._conn() as c:
            n = self._sync_on_disk(c)
        self.sync_item_statuses()
        return n

    def local_summary(self) -> dict:
        """What the local index currently does to the database (informational; skipping needs skip_local on)."""
        q = {"files": "SELECT COUNT(*) FROM local_files",
             "items_matched": "SELECT COUNT(*) FROM items WHERE " + _LOCAL_MATCH.format(t="items"),
             "items_on_disk": "SELECT COUNT(*) FROM items WHERE status='on_disk'",
             "items_new_skipped": "SELECT COUNT(*) FROM items WHERE status IN ('new','on_disk') AND " + _LOCAL_MATCH.format(t="items"),
             "links_skipped": "SELECT COUNT(*) FROM links WHERE host_key IS NOT NULL AND status IN ('pending','failed') "
                              "AND " + _LOCAL_MATCH.format(t="links")}
        with self._conn() as c:
            return {k: c.execute(sql).fetchone()[0] for k, sql in q.items()}

    def known_item_ids(self, source: str, ids: Sequence[str]) -> set[str]:
        out: set[str] = set()
        with self._conn() as c:
            for i in range(0, len(ids), 500):
                chunk = list(ids[i:i + 500])
                out.update(r[0] for r in c.execute(
                    f"SELECT item_id FROM items WHERE source=? AND item_id IN ({','.join('?' * len(chunk))})",
                    [source, *chunk]))
        return out

    def release_links(self, ids: Sequence[int]) -> None:
        """Give back claimed-but-never-started links (user pressed Stop): not a real attempt."""
        with self._conn() as c:
            c.executemany("UPDATE links SET status='pending', attempts=MAX(attempts-1,0), "
                          "updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='downloading'", [(i,) for i in ids])

    def requeue(self, ids: Sequence[int]) -> int:
        """Manual retry: failed links go back to pending with a fresh attempt budget."""
        if not ids:
            return 0
        return self._exec(f"UPDATE links SET status='pending', attempts=0, error=NULL, updated_at=CURRENT_TIMESTAMP "
                          f"WHERE status='failed' AND id IN ({','.join('?' * len(ids))})", list(ids))

    def item_link_ids(self, source: str, item_id: str) -> list[int]:
        with self._conn() as c:
            return [r[0] for r in c.execute(
                "SELECT id FROM links WHERE source=? AND item_id=? AND host_key IS NOT NULL "
                "AND status IN ('pending','failed') ORDER BY id", (source, item_id))]

    # ---- read-only queries for the UI
    _LINKS_OF = "SELECT COUNT(*) FROM links l WHERE l.source=i.source AND l.item_id=i.item_id AND l.status{}"
    _HAS = "EXISTS (SELECT 1 FROM links l WHERE l.source=i.source AND l.item_id=i.item_id AND l.status='{}')"

    def list_items(self, source: str | None = None, status: str | None = None, q: str | None = None,
                   limit: int = 50, offset: int = 0, latest: bool = False) -> tuple[int, list[dict]]:
        where: list[str] = [self._IN_RUN.format(t="i")] if latest else []
        args: list = []
        if source:
            where.append("i.source=?"); args.append(source)
        if status in ("new", "links_fetched", "downloaded", "on_disk"):
            where.append("i.status=?"); args.append(status)
        elif status in ("downloading", "failed", "pending"):
            where.append(self._HAS.format(status))
        if q:
            where.append("(i.title LIKE ? OR i.item_id LIKE ? OR i.author LIKE ?)"); args += [f"%{q}%"] * 3
        w = (" WHERE " + " AND ".join(where)) if where else ""
        n = lambda cond: "(" + self._LINKS_OF.format(cond) + ")"
        cols = ("i.source, i.item_id, i.title, i.author, i.category, i.url, i.posted_at, i.status, i.updated_at, "
                + n(" NOT IN ('skipped','standby')") + " AS links_total, " + n("='done'") + " AS links_done, "
                + n("='downloading'") + " AS links_active, " + n("='failed'") + " AS links_failed, "
                + "(SELECT COUNT(*) FROM local_files f WHERE f.item_id=i.item_id AND (f.source IS NULL OR f.source=i.source))"
                + " AS local_files")
        with self._conn() as c:
            total = c.execute(f"SELECT COUNT(*) FROM items i{w}", args).fetchone()[0]
            rows = c.execute(f"SELECT {cols} FROM items i{w} ORDER BY i.posted_at DESC, i.item_id DESC LIMIT ? OFFSET ?",
                             args + [limit, offset]).fetchall()
        return total, [dict(r) for r in rows]

    def list_links(self, status: str | None = None, source: str | None = None, q: str | None = None,
                   item: tuple[str, str] | None = None, limit: int = 50, offset: int = 0,
                   latest: bool = False) -> tuple[int, list[dict]]:
        where: list[str] = [self._IN_RUN.format(t="l")] if latest else []
        args: list = []
        if status:
            where.append("l.status=?"); args.append(status)
        if source:
            where.append("l.source=?"); args.append(source)
        if item:
            where.append("l.source=? AND l.item_id=?"); args += list(item)
        if q:
            where.append("(i.title LIKE ? OR l.url LIKE ? OR l.item_id LIKE ?)"); args += [f"%{q}%"] * 3
        w = (" WHERE " + " AND ".join(where)) if where else ""
        frm = "FROM links l LEFT JOIN items i ON i.source=l.source AND i.item_id=l.item_id"
        order = "l.id" if item else "l.updated_at DESC, l.id DESC"
        with self._conn() as c:
            total = c.execute(f"SELECT COUNT(*) {frm}{w}", args).fetchone()[0]
            rows = c.execute(f"SELECT l.id, l.source, l.item_id, l.url, l.host_key, l.status, l.attempts, "
                             f"l.saved_path, l.error, l.updated_at, i.title {frm}{w} ORDER BY {order} LIMIT ? OFFSET ?",
                             args + [limit, offset]).fetchall()
        return total, [dict(r) for r in rows]

    def links_by_ids(self, ids: Sequence[int]) -> list[dict]:
        if not ids:
            return []
        with self._conn() as c:
            return [dict(r) for r in c.execute(
                "SELECT l.id, l.source, l.item_id, l.url, l.host_key, l.attempts, i.title FROM links l "
                "LEFT JOIN items i ON i.source=l.source AND i.item_id=l.item_id "
                f"WHERE l.id IN ({','.join('?' * len(ids))})", list(ids))]

    def stats(self, latest: bool = False) -> dict[str, dict[str, int]]:
        where = lambda t: f" WHERE {self._IN_RUN.format(t=t)}" if latest else ""
        with self._conn() as c:
            return {t: {f"{r['source']}:{r['status']}": r["n"] for r in c.execute(
                f"SELECT source, status, COUNT(*) n FROM {t}{where(t)} GROUP BY source, status")}
                for t in ("items", "links")}

    def table_names(self) -> list[str]:
        with self._conn() as c:
            return [r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]

    def clear(self, tables: Sequence[str] | None = None) -> list[str]:
        known = self.table_names()
        targets = list(tables or known)
        if bad := [t for t in targets if t not in known]:
            raise ConfigError(f"Unknown table(s): {', '.join(bad)}")
        with self._conn() as c:
            seq = c.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").fetchone()
            for t in targets:
                c.execute(f'DELETE FROM "{t}"')
                if seq:
                    c.execute("DELETE FROM sqlite_sequence WHERE name=?", (t,))
        return targets

    def read_legacy(self, table: str) -> list[dict]:
        if not _IDENT.match(table):
            raise ConfigError(f"Bad table name: {table!r}")
        with self._conn() as c:
            return [dict(r) for r in c.execute(f'SELECT * FROM "{table}"')]
