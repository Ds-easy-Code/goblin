"""Forum listing URLs managed from the desktop app, kept in their own file so user configs are never edited."""

import json
import re
from pathlib import Path
from urllib.parse import urlparse

from shared import envfile
from shared.paths import ROOT
from automation.core.base import DESKTOP_SOURCES, ConfigError, Settings, load_sources

IPS_PROFILE = {
    "extractor": "forum",
    "page_param": "page",
    "id_regex": r"/topic/(\d+)(?:-|/|$)",
    "exclude_same_host": True,
    "selectors": {
        "rows": ["#ipsLayout_mainArea ol.cTopicList .tthumb_gal_item"],
        "topic_link": [".tthumb_gal_title a[href*='/topic/']", "a[href*='/topic/']"],
        "time": "time[datetime]",
        "post_content": ["article.cPost [data-role='commentContent']"],
    },
}


def _file(root: Path) -> Path:
    return root / DESKTOP_SOURCES


def slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", text).strip("-._")[:60] or "source"


def category(url: str) -> str:
    parts = [p for p in urlparse(url).path.split("/") if p]
    return slug(parts[1] if len(parts) > 1 and parts[0] == "forum" else urlparse(url).netloc)


def _settings(root: Path) -> Settings:
    return Settings.from_env(envfile.merged_env(root), root=root)


def _configured(root: Path) -> dict[str, str]:
    """Every source that currently loads: {id: listing_url}. Raises if the config is broken."""
    files = _settings(root).source_files
    if files == (root / "config/sources.json",):  # only the shipped example
        return {}
    return {k: v.listing_url for k, v in load_sources(*files).items()}


def load(root: Path = ROOT) -> dict[str, str]:
    """URLs added from the desktop app."""
    path = _file(root)
    data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    return {k: v["listing_url"] for k, v in data.get("sources", {}).items()}


def save(sources: dict[str, str], root: Path = ROOT) -> None:
    path = _file(root)
    if not sources:
        path.unlink(missing_ok=True)
        return
    old = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    first, previous = not old, old.get("sources", {})
    data = {"profiles": {**old.get("profiles", {}), "desktop_ips": IPS_PROFILE},
            "sources": {k: {**previous.get(k, {"profile": "desktop_ips"}), "listing_url": v}
                        for k, v in sources.items()}}
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = path.read_bytes() if path.is_file() else None
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    try:
        _configured(root)  # never leave behind a config that does not load
    except ConfigError:
        path.write_bytes(backup) if backup else path.unlink()
        raise
    s = _settings(root)
    if first and s.sources_file == root / "config/sources.json":
        envfile.update(root, {"GOBLIN_FETCHER": "automation.core.browser_fetcher:BrowserFetcher"})


def add(url: str, root: Path = ROOT) -> str:
    existing = _configured(root)
    for sid, known in existing.items():
        if known == url:
            return sid
    base = sid = category(url)
    n = 2
    while sid in existing:
        sid, n = f"{base}-{n}", n + 1
    save({**load(root), sid: url}, root)
    return sid
