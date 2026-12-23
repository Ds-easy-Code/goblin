"""Local web UI for Goblin.   uv run ui.py   (then open http://127.0.0.1:8765)

Stdlib-only HTTP server. One pipeline job runs at a time (scrape / links / download / run);
the page polls /api/state to show what is queued, what is downloading right now, and the log.
"""

import argparse
import json
import logging
import os
import sys
import threading
import time
import traceback
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from shared.paths import ROOT

HERE = Path(__file__).resolve().parent
os.chdir(ROOT)  # relative paths behave the same wherever it is launched from

from shared import envfile  # noqa: E402
from automation.core.runner import build_pipeline  # noqa: E402
from automation.core.localfiles import refresh_local_index  # noqa: E402
from automation.core.base import (ConfigError, GoblinError, Settings, configure_logging, load_object,  # noqa: E402
                  load_sources, log, parse_items)

KINDS = {"scrape", "links", "download", "run", "retry"}


# ---- log capture ------------------------------------------------------------------------
class LogBuffer(logging.Handler):
    """Keeps the last N log records in memory so the page can tail them."""

    def __init__(self, size: int = 2000) -> None:
        super().__init__(logging.INFO)
        self.rows: deque = deque(maxlen=size)
        self.seq = 0
        self._lk = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        with self._lk:
            self.seq += 1
            self.rows.append({"n": self.seq, "t": record.created, "level": record.levelname,
                              "msg": record.getMessage()})

    def since(self, n: int) -> tuple[list[dict], int]:
        with self._lk:
            return [r for r in self.rows if r["n"] > n], self.seq


# ---- job runner -------------------------------------------------------------------------
class Busy(Exception):
    pass


class Jobs:
    def __init__(self, load, store) -> None:
        self.load, self.store = load, store   # load() re-reads .env, so every job starts from the saved settings
        self.lock = threading.Lock()
        self.job: dict | None = None
        self.pipe = None
        self._n = 0

    @property
    def running(self) -> bool:
        return bool(self.job and self.job["running"])

    def ensure_idle(self) -> None:
        if self.running:
            raise Busy("A job is already running")

    def start(self, kind: str, link_ids: list[int] | None = None) -> dict:
        with self.lock:
            self.ensure_idle()
            self._n += 1
            self.job = {"id": self._n, "kind": kind, "running": True, "cancelling": False,
                        "started": time.time(), "finished": None, "error": None, "result": None}
            threading.Thread(target=self._run, args=(self.job, kind, link_ids), daemon=True).start()
            return self.job

    def stop(self) -> bool:
        with self.lock:
            if not self.running or self.pipe is None:
                return False
            self.job["cancelling"] = True
            self.pipe.cancel.set()
            log("Stop requested: finishing downloads already in progress, returning the rest to pending")
            return True

    def _run(self, job: dict, kind: str, link_ids: list[int] | None) -> None:
        try:
            # Everything comes from .env (the UI writes its changes there), re-read at the start of each job.
            s = self.load()
            pipe = self.pipe = build_pipeline(s)
            src, items, limit, workers, link_workers = None, None, s.max_links or None, None, None
            res: dict = {}
            log(f"Job #{job['id']} started: {kind}")
            if kind in ("scrape", "run"):
                res["scraped"] = pipe.scrape(src, items)
            if kind in ("links", "run") and not pipe.cancel.is_set():
                res["links_for"] = pipe.collect_links(src, limit if kind == "links" else None, link_workers)
            if kind in ("download", "run", "retry") and not pipe.cancel.is_set():
                ok, failed = pipe.download(src, None if kind == "retry" else limit, workers, link_ids=link_ids)
                res.update(ok=ok, failed=failed)
            job["result"] = res
            log(f"Job #{job['id']} {'stopped' if pipe.cancel.is_set() else 'finished'}: {res}")
        except GoblinError as exc:
            job["error"] = str(exc)
            log(f"Job #{job['id']} failed: {exc}", "ERROR")
        except Exception as exc:  # never let the thread die silently
            job["error"] = f"{type(exc).__name__}: {exc}"
            log(f"Job #{job['id']} crashed:\n{traceback.format_exc()}", "ERROR")
        finally:
            job["running"] = False
            job["finished"] = time.time()


# ---- HTTP ---------------------------------------------------------------------------------
def _int(v, lo: int = 1, hi: int = 100_000) -> int | None:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return n if lo <= n <= hi else None


class App:
    def __init__(self, base: Settings, store, buf: LogBuffer, allowed_hosts: set[str]) -> None:
        self.base, self.store, self.buf, self.allowed_hosts = base, store, buf, allowed_hosts
        self.root = base.root
        self.jobs = Jobs(self.settings, store)

    def settings(self) -> Settings:
        """The current settings, read from .env each time (the file wins over the process environment)."""
        try:
            self.base = Settings.from_env(envfile.merged_env(self.root), root=self.root)
        except ConfigError as exc:   # a hand-edit broke the file: keep the last good values, say so in the log
            log(f".env has an invalid value, using the last good settings: {exc}", "WARNING")
        return self.base

    def sources(self) -> list[dict]:
        try:
            return [{"id": k, "enabled": v.enabled} for k, v in load_sources(*self.settings().source_files).items()]
        except ConfigError:
            return []

    def state(self, latest: bool = False) -> dict:
        totals: dict[str, dict[str, int]] = {"items": {}, "links": {}}
        for table, rows in self.store.stats(latest).items():
            for key, n in rows.items():
                st = key.rsplit(":", 1)[1]
                totals[table][st] = totals[table].get(st, 0) + n
        pipe, job, now = self.jobs.pipe, self.jobs.job, time.time()
        active = []
        if pipe is not None and self.jobs.running:
            started = dict(pipe.active)
            for row in self.store.links_by_ids(list(started)):
                row["elapsed"] = now - started[row["id"]]
                active.append(row)
            active.sort(key=lambda r: -r["elapsed"])
        hosts = []
        if pipe is not None and self.jobs.running and active:
            for key, h in pipe.hosts.items():
                busy = sum(1 for r in active if r["host_key"] == key)
                if busy:
                    hosts.append({"key": key, "active": busy, "cap": h.max_concurrency})
        downloading = totals["links"].get("downloading", 0)
        return {"now": now, "job": job, "progress": dict(pipe.progress) if pipe else None,
                "totals": totals, "active": active, "hosts": hosts, "queued": max(0, downloading - len(active)),
                "sources": self.sources(),
                "settings": self.settings_view()}

    def settings_view(self) -> dict:
        s = self.settings()
        return {"skip_local": s.skip_local, "local_dirs": list(s.local_dirs), "default_items": s.default_items,
                "workers": s.dl_workers, "link_workers": s.links_workers, "headless": s.dl_headless,
                "headed": not s.dl_headless, "refresh": s.http_refresh, "max_links": s.max_links,
                "selected_sources": list(s.selected_sources), "source_items": dict(s.source_items),
                "download_dir": str(s.download_dir), "db_path": str(s.db_path),
                "env_file": str(envfile.env_path(self.root))}

    # -- POST actions
    def run(self, body: dict) -> dict:
        kind = body.get("kind")
        if kind not in KINDS - {"retry"}:
            raise ValueError("Unknown job kind")
        self.jobs.ensure_idle()
        updates = self._updates(body)   # validates everything before anything is written
        if body.get("skip_local") and not (self._dirs(body.get("local_dirs")) or self.settings().local_dirs):
            raise ValueError("Local check is ticked but no folder is set. Add at least one folder, or untick it.")
        envfile.update(self.root, updates)   # what the UI shows is what .env holds, and what the job reads
        return {"job": self.jobs.start(kind)}

    def _updates(self, body: dict) -> dict[str, str]:
        """UI fields (only those present in `body`) -> {ENV_KEY: value}. Raises ValueError / ConfigError if invalid."""
        known = {x["id"] for x in self.sources()}
        dflt, up = Settings(), {}
        flag = lambda v: "true" if v else "false"
        if "sources" in body:
            up["GOBLIN_SELECTED_SOURCES"] = ",".join(x for x in (body["sources"] or []) if x in known)
        if "items" in body:
            raw = body["items"] if isinstance(body["items"], dict) else {}
            specs = {k: str(v).strip() for k, v in raw.items() if k in known and str(v).strip()}
            self._items(specs, list(specs))   # a bad spec is rejected here (HTTP 400), not at run time
            up["GOBLIN_SOURCE_ITEMS"] = ",".join(f"{k}={v}" for k, v in specs.items())
        if "limit" in body:
            up["GOBLIN_MAX_LINKS"] = str(_int(body["limit"]) or 0)
        if "workers" in body:
            up["GOBLIN_DL_WORKERS"] = str(_int(body["workers"], 1, 32) or dflt.dl_workers)
        if "link_workers" in body:
            up["GOBLIN_LINKS_WORKERS"] = str(_int(body["link_workers"], 1, 16) or dflt.links_workers)
        if "headed" in body:
            up["GOBLIN_DL_HEADLESS"] = flag(not body["headed"])
        if "refresh" in body:
            up["GOBLIN_HTTP_REFRESH"] = flag(body["refresh"])
        if "skip_local" in body:
            up["GOBLIN_SKIP_LOCAL"] = flag(body["skip_local"])
        if "local_dirs" in body:
            dirs = self._dirs(body["local_dirs"])
            if bad := [d for d in dirs if "," in d]:
                raise ValueError(f"A folder path cannot contain a comma (the list in .env is comma separated): {bad[0]}")
            up["GOBLIN_LOCAL_DIRS"] = ",".join(dirs)
        return up

    def save_settings(self, body: dict) -> dict:
        """Persist UI changes to .env (the only place settings live) and return what is now in effect."""
        envfile.update(self.root, self._updates(body))
        return {"settings": self.settings_view()}

    @staticmethod
    def _dirs(raw) -> list[str]:
        return [str(x).strip() for x in (raw if isinstance(raw, list) else []) if str(x).strip()]

    def local_summary(self) -> dict:
        return self.store.local_summary()

    def local_scan(self, body: dict) -> dict:
        """Index the folders now (also useful to check the setup) and report what was found."""
        if dirs := self._dirs(body.get("dirs")):
            self.save_settings({"local_dirs": dirs})   # the folder box is a .env setting too
        rep = refresh_local_index(self.settings(), [x["id"] for x in self.sources()], self.store)
        return {**self.local_summary(), "files": rep.files, "unmatched": rep.unmatched, "partial": rep.partial,
                "empty": rep.empty, "samples": rep.samples,
                "folders": [{"path": f.path, "source": f.source, "exists": f.exists, "files": f.files} for f in rep.folders]}

    @staticmethod
    def _items(raw, srcs: list[str]) -> dict | None:
        """UI sends {source_id: '51-100'}; blank falls back to the default item count."""
        if isinstance(raw, dict):
            return {k: parse_items(v) for k, v in raw.items() if k in srcs and str(v).strip()} or None
        if raw not in (None, ""):
            return {k: parse_items(raw) for k in srcs}  # one spec for every selected source
        return None

    def reset_failed(self) -> dict:
        self.jobs.ensure_idle()
        return {"reset": self.store.reset_failed()}

    def retry_link(self, body: dict) -> dict:
        self.jobs.ensure_idle()
        lid = _int(body.get("id"))
        if lid is None:
            raise ValueError("id required")
        self.store.requeue([lid])
        return {"job": self.jobs.start("retry", [lid])}

    def download_item(self, body: dict) -> dict:
        self.jobs.ensure_idle()
        ids = self.store.item_link_ids(str(body.get("source", "")), str(body.get("item_id", "")))
        if not ids:
            raise ValueError("Nothing to download for this item (no pending or failed downloadable links)")
        self.store.requeue(ids)
        return {"job": self.jobs.start("retry", ids)}


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "GoblinUI"

        def log_message(self, *a) -> None:  # keep the terminal quiet
            pass

        def _send(self, code: int, payload, ctype: str = "application/json; charset=utf-8") -> None:
            body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _host_ok(self) -> bool:  # blocks DNS-rebinding: only our own host names are served
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
            return host in app.allowed_hosts

        def do_GET(self) -> None:
            if not self._host_ok():
                return self._send(403, {"error": "bad host"})
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            try:
                if u.path in ("/", "/index.html"):
                    return self._send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
                if u.path == "/api/state":
                    return self._send(200, app.state(latest=q.get("latest") == "1"))
                if u.path == "/api/local":
                    return self._send(200, app.local_summary())
                if u.path == "/api/logs":
                    rows, last = app.buf.since(_int(q.get("since"), 0) or 0)
                    return self._send(200, {"entries": rows, "last": last})
                limit, offset = _int(q.get("limit"), 1, 500) or 50, _int(q.get("offset"), 0) or 0
                if u.path == "/api/items":
                    total, rows = app.store.list_items(q.get("source"), q.get("status"), q.get("q"), limit, offset,
                                                       latest=q.get("latest") == "1")
                    return self._send(200, {"total": total, "rows": rows})
                if u.path == "/api/links":
                    item = (q["source"], q["item_id"]) if q.get("item_id") and q.get("source") else None
                    total, rows = app.store.list_links(q.get("status"), q.get("source"), q.get("q"), item, limit, offset,
                                                       latest=q.get("latest") == "1")
                    return self._send(200, {"total": total, "rows": rows})
                self._send(404, {"error": "not found"})
            except Exception as exc:
                self._send(500, {"error": f"{type(exc).__name__}: {exc}"})

        def do_POST(self) -> None:
            # Custom header + JSON body => a random website cannot trigger actions via the browser.
            if not self._host_ok() or self.headers.get("X-Goblin") != "1":
                return self._send(403, {"error": "forbidden"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}") if n else {}
                path = urlparse(self.path).path
                if path == "/api/run":
                    return self._send(200, app.run(body))
                if path == "/api/settings":
                    return self._send(200, app.save_settings(body))
                if path == "/api/local-scan":
                    return self._send(200, app.local_scan(body))
                if path == "/api/stop":
                    return self._send(200, {"stopping": app.jobs.stop()})
                if path == "/api/reset-failed":
                    return self._send(200, app.reset_failed())
                if path == "/api/retry-link":
                    return self._send(200, app.retry_link(body))
                if path == "/api/download-item":
                    return self._send(200, app.download_item(body))
                self._send(404, {"error": "not found"})
            except Busy as exc:
                self._send(409, {"error": str(exc)})
            except (ValueError, ConfigError) as exc:
                self._send(400, {"error": str(exc)})
            except Exception as exc:
                self._send(500, {"error": f"{type(exc).__name__}: {exc}"})

    return Handler


def main() -> int:
    ap = argparse.ArgumentParser(description="Goblin web UI")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--allow-remote", action="store_true",
                    help="listen on a non-local address (there is no login: only on a network you fully trust)")
    a = ap.parse_args()
    if a.host not in ("127.0.0.1", "localhost", "::1") and not a.allow_remote:
        print(f"Refusing to listen on {a.host}: the UI has no login. Use --allow-remote if you really mean it.",
              file=sys.stderr)
        return 2

    s = Settings.from_env()
    configure_logging(s)
    buf = LogBuffer()
    logging.getLogger("goblin.pipeline").addHandler(buf)
    store = load_object(s.store)(s)
    app = App(s, store, buf, {"127.0.0.1", "localhost", "::1", a.host.lower()})

    try:
        srv = ThreadingHTTPServer((a.host, a.port), make_handler(app))
    except OSError as exc:
        print(f"Cannot listen on {a.host}:{a.port}: {exc}\nTry: uv run automation web --port 8766", file=sys.stderr)
        return 2
    url = f"http://{a.host}:{a.port}"
    print(f"Goblin UI running at {url}   (Ctrl+C to quit)")
    log(f"UI started at {url}")
    if not a.no_browser:
        threading.Timer(0.6, webbrowser.open, args=(url,)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")
        if app.jobs.running:
            app.jobs.stop()
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
