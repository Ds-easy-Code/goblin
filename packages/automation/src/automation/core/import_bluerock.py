"""One-time import of the old desktop app's automation.db and .env settings."""

import json
import sqlite3
from contextlib import closing

from shared import config, envfile
from shared.paths import ROOT
from automation.core import listings
from automation.core.base import Item, Settings, load_hosts, load_object

STATUS = {"downloaded": "done", "failed": "failed"}


def run(db_path: str) -> str:
    specs, ids = {}, {}
    for entry in config.get_json("AUTOMATION_FORUM_URLS", []) or []:
        entry = {"url": entry} if isinstance(entry, str) else entry
        sid = listings.add(entry["url"])
        specs[sid], ids[listings.category(entry["url"])] = str(entry.get("limit", 20)), sid
    updates = {}
    if specs:
        updates["GOBLIN_SOURCE_ITEMS"] = ",".join(f"{k}={v}" for k, v in specs.items())
    if folder := config.get("AUTOMATION_DOWNLOAD_DIR") or config.get("PLAYER_DEFAULT_SAVE_DIR"):
        updates["GOBLIN_DOWNLOAD_DIR"] = folder
    envfile.update(ROOT, updates)

    s = Settings.from_env()
    store, hosts = load_object(s.store)(s), load_hosts(s.hosts_file)
    with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        topics = db.execute("SELECT * FROM topics").fetchall()
        has_queue = db.execute("SELECT 1 FROM sqlite_master WHERE name='downloads'").fetchone()
        queue = db.execute("SELECT * FROM downloads").fetchall() if has_queue else []
    done = {(r["site"], r["topic_id"], r["url"]): r["status"] for r in queue}
    for t in topics:
        name = listings.slug(t["category"] or "imported")
        source = ids.get(name, name)
        item_id = str(t["topic_id"])
        posted = t["created_at"].replace("T", " ").rstrip("Z") or None
        store.upsert_items([Item(source, item_id, t["title"], t["url"], category=t["category"], posted_at=posted)])
        rows = []
        for url in dict.fromkeys(u.strip() for u in t["download_links"].splitlines() if u.strip()):
            host = hosts.resolve(url)
            status = STATUS.get(done.get((t["site"], t["topic_id"], url)), "pending")
            rows.append((url, host.key if host else None, status if host or status == "done" else "skipped"))
        if rows:
            store.save_links(source, item_id, rows)
    store.sync_item_statuses()
    return f"Imported {len(topics)} topic(s) and {len(specs)} listing URL(s)"
