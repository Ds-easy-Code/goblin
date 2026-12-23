"""Pipeline + CLI.   python app.py --help"""

import argparse
import json
import queue
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path

from automation.core.joblock import job_lock
from automation.core.localfiles import describe_report, refresh_local_index
from automation.core.base import (ConfigError, DownloadJob, FetchError, GoblinError, HostRegistry, Item, Settings,
                  SourceConfig, configure_logging, load_hosts, load_object, load_sources, log,
                  ItemSpec, parse_items)


class Cancelled(Exception):
    """Raised inside a download worker when Stop was requested before it started."""


class Pipeline:
    """scrape (listing->items) -> collect_links (item page->links) -> download (links->files)."""

    def __init__(self, s: Settings, store, sources: dict[str, SourceConfig], hosts: HostRegistry) -> None:
        self.s, self.store, self.sources, self.hosts = s, store, sources, hosts
        self._cache: dict = {}
        self._lock = threading.Lock()
        # live state, read by the UI
        self.cancel = threading.Event()
        self.active: dict[int, float] = {}   # link_id -> start time, for downloads actually running
        self.progress: dict = {"phase": None, "done": 0, "total": 0, "ok": 0, "failed": 0, "cancelled": 0}

    def _phase(self, name: str, total: int = 0, workers: int | None = None) -> None:
        self.progress = {"phase": name, "done": 0, "total": total, "ok": 0, "failed": 0, "cancelled": 0,
                         "workers": workers}

    def _get(self, key, build):  # components are built lazily, once, from .env-configured classes
        with self._lock:
            if key not in self._cache:
                self._cache[key] = build()
            return self._cache[key]

    def _cls(self, registry: dict, name: str, kind: str):
        if name not in registry:
            raise ConfigError(f"Unknown {kind} {name!r}; registered: {', '.join(registry) or '(none)'}")
        return load_object(registry[name])

    def fetcher(self, src):
        return self._get(("f", src.id), lambda: load_object(self.s.fetcher)(self.s, src))

    def extractor(self, src):
        return self._get(("e", src.id), lambda: self._cls(self.s.extractors, src.extractor, "extractor")(src))

    def downloader(self, host):
        return self._get(("d", host.key), lambda: self._cls(self.s.downloaders, host.downloader, "downloader")(self.s, host))

    def select(self, ids: list[str] | None) -> list[SourceConfig]:
        if not ids and self.s.selected_sources:  # the UI's ticked sources live in .env (GOBLIN_SELECTED_SOURCES)
            ids = [i for i in self.s.selected_sources if i in self.sources]
            if len(ids) != len(self.s.selected_sources):
                log("GOBLIN_SELECTED_SOURCES names a source that is not in the sources config; ignored", "WARNING")
        if not ids:
            return [x for x in self.sources.values() if x.enabled]
        if missing := [i for i in ids if i not in self.sources]:
            raise ConfigError(f"Unknown source(s): {', '.join(missing)}")
        return [self.sources[i] for i in ids]

    def sync_local(self) -> None:
        """If 'skip local' is on: re-scan the folders so the index matches what is on disk right now."""
        if not self.s.skip_local:
            return
        if not self.s.local_dirs:
            self.store.replace_local_files([])
            log("Local check is on but no folders are set (GOBLIN_LOCAL_DIRS / the folder box)", "WARNING")
            return
        rep = refresh_local_index(self.s, list(self.sources), self.store)
        sm = self.store.local_summary()
        log(f"Local check: {rep.files} file(s) in {sum(1 for f in rep.folders if f.exists)} folder(s); "
            f"{sm['items_on_disk']} item(s) marked on_disk; skipping {sm['items_new_skipped']} item(s) "
            f"and {sm['links_skipped']} pending link(s) already on disk")
        for f in rep.folders:
            if not f.exists:
                log(f"Local folder not found: {f.path}", "WARNING")

    def item_spec(self, src, items) -> ItemSpec:
        """`items` may be one spec for every source (int / '50' / ItemSpec), a {source_id: spec} mapping, or None.
        Nothing given -> GOBLIN_SOURCE_ITEMS for that source -> GOBLIN_DEFAULT_ITEMS."""
        if isinstance(items, Mapping):
            items = items.get(src.id)
        return parse_items(items or self.s.source_items.get(src.id) or self.s.default_items)

    def scrape(self, ids=None, items=None) -> int:
        total, base = 0, 0
        srcs = self.select(ids)
        plan = {src.id: self.item_spec(src, items) for src in srcs}
        self._phase("scrape", sum(spec.count for spec in plan.values()))
        self.store.start_run()  # history is kept; the dashboard just shows this run
        for src in srcs:
            spec = plan[src.id]
            log(f"[{src.id}] scraping {spec}")
            got = self._collect_listing(src, spec, base)
            if got:
                total += self.store.upsert_items(got)
                self.store.mark_on_disk()  # new items whose file is already in a scanned folder
            elif spec.new_only:
                log(f"[{src.id}] nothing new in the scanned part of the listing")
            else:
                log(f"[{src.id}] no items extracted; db unchanged", "WARNING")
            base += spec.count
            self.progress["done"] = base
        return total

    def _collect_listing(self, src, spec: ItemSpec, base: int) -> list[Item]:
        """Walk the listing page by page (newest first) until `spec` is satisfied. Pages are an internal detail."""
        fetch, ext = self.fetcher(src), self.extractor(src)
        want, cap = spec.count, self.s.max_scan_pages
        seen: set[str] = set()
        out: list[Item] = []
        pos, page = 0, 1  # pos = listing position of the last item consumed (window mode)
        while len(out) < want:
            if self.cancel.is_set():
                break
            if page > cap:
                log(f"[{src.id}] stopped after {cap} listing pages (GOBLIN_MAX_SCAN_PAGES) "
                    f"with {len(out)}/{want} items", "WARNING")
                break
            url = ext.page_url(page)
            discard = getattr(fetch, "discard", lambda _url: None)
            try:
                discard(url)  # listings change: never serve them from the cache
                html = fetch.fetch(url)
            except FetchError as exc:
                log(f"[{src.id}] page {page}: {exc}", "ERROR")
                self.progress["failed"] += 1
                break  # don't hammer a site that is already blocking us
            fresh = [i for i in ext.parse_listing(html, url) if i.item_id not in seen]
            seen.update(i.item_id for i in fresh)
            self.progress["ok"] += 1
            if not fresh:
                log(f"[{src.id}] page {page}: end of listing")
                break
            if not spec.new_only and page == 1 and spec.start > len(fresh):
                # Page 1 told us the page size: go straight to the page holding item #start
                # instead of fetching every page before it (fewer requests to the site).
                per_page = len(fresh)
                page = (spec.start - 1) // per_page + 1
                pos = (page - 1) * per_page
                log(f"[{src.id}] {per_page} items per page; jumping to page {page} for item {spec.start}")
                continue
            known = self.store.known_item_ids(src.id, [i.item_id for i in fresh]) if spec.new_only else ()
            added = 0
            for it in fresh:
                if spec.new_only:
                    if it.item_id in known:
                        continue
                else:
                    pos += 1
                    if pos < spec.start:
                        continue
                    if pos > spec.stop:
                        break
                out.append(it)
                added += 1
                if len(out) >= want:
                    break
            self.progress["done"] = base + len(out)
            log(f"[{src.id}] page {page}: kept {added} item(s), {len(out)}/{want}")
            page += 1
        return out

    def apply_priorities(self) -> int:
        """Host priority: an item downloads from its best-priority host only; others wait as 'standby'."""
        n = self.store.apply_priorities({k: h.priority for k, h in self.hosts.items()})
        if n:
            log(f"Host priority applied: {n} link(s) moved between pending and standby")
        return n

    def new_fetcher(self, src):
        """A private fetcher instance (own session + pacing) for one worker thread."""
        return load_object(self.s.fetcher)(self.s, src)

    @staticmethod
    def _links(fetcher, ext, html: str, url: str) -> list[str]:
        try:
            return ext.parse_links(html, url)
        except FetchError:
            getattr(fetcher, "discard", lambda _url: None)(url)  # do not keep a bad page
            raise

    def collect_links(self, ids=None, limit: int | None = None, workers: int | None = None) -> int:
        """Item pages -> links. With workers>1 each worker owns a fetcher, so every worker keeps its own
        polite delay; the request rate to the site is roughly workers x (1 / average delay)."""
        workers = max(1, workers or self.s.links_workers)
        n = 0
        self._phase("links", workers=workers)
        self.sync_local()
        for src in self.select(ids):
            ext = self.extractor(src)
            todo = self.store.items_needing_links(src.id, limit, self.s.skip_local)
            self.progress["total"] += len(todo)
            if not todo:
                continue
            pool: queue.Queue = queue.Queue()  # a fetcher is checked out by exactly one thread at a time
            fetchers = [self.fetcher(src)] + [self.new_fetcher(src) for _ in range(min(workers, len(todo)) - 1)]
            # Every fetcher's first request is un-paced, so N workers would hit the site in the same instant
            # (a burst that bot protection notices). Spread the first requests across one average delay window.
            window = (self.s.http_min_delay + self.s.http_max_delay) / 2
            offsets = {id(f): window * i / len(fetchers) for i, f in enumerate(fetchers)}
            for f in fetchers:
                pool.put(f)

            def work(item, src=src, ext=ext, pool=pool):
                if self.cancel.is_set():
                    return "cancelled", None
                fetcher = pool.get()
                try:
                    if first := offsets.pop(id(fetcher), 0):
                        time.sleep(first)
                        if self.cancel.is_set():
                            return "cancelled", None
                    html = fetcher.fetch(item.url)
                except FetchError as exc:
                    log(f"[{src.id}] item {item.item_id}: {exc}", "ERROR")
                    return "failed", None  # stays 'new'; retried next run
                finally:
                    pool.put(fetcher)
                rows = [(u, h.key if h else None, "pending" if h else "skipped")
                        for u in self._links(fetcher, ext, html, item.url) for h in [self.hosts.resolve(u)]]
                self.store.save_links(src.id, item.item_id, rows)
                log(f"[{src.id}] item {item.item_id}: {len(rows)} link(s), {sum(1 for r in rows if r[1])} downloadable")
                return "ok", rows

            with ThreadPoolExecutor(min(workers, len(todo))) as ex:
                futs = {ex.submit(work, it): it for it in todo}
                for fut in as_completed(futs):  # progress is only touched from this thread
                    try:
                        state, _ = fut.result()
                    except Exception as exc:  # one bad page must not kill the run
                        log(f"[{src.id}] item {futs[fut].item_id}: {type(exc).__name__}: {exc}", "ERROR")
                        state = "failed"
                    if state == "cancelled":
                        continue
                    self.progress["done"] += 1
                    if state == "ok":
                        n += 1
                        self.progress["ok"] += 1
                    else:
                        self.progress["failed"] += 1
        self.apply_priorities()
        return n

    def download(self, ids=None, limit: int | None = None, workers: int | None = None,
                 link_ids: list[int] | None = None) -> tuple[int, int]:
        with job_lock(self.s.db_path):
            return self._download(ids, limit, workers, link_ids)

    def _download(self, ids, limit, workers, link_ids) -> tuple[int, int]:
        self.store.reset_stale()  # safe: holding the lock means no other job is downloading
        self.store.drop_unknown_hosts([k for k, _ in self.hosts.items()])
        for link in self.store.skipped_links():  # newly added host configs apply retroactively
            if host := self.hosts.resolve(link.url):
                self.store.assign_host(link.id, host.key)
        self.apply_priorities()  # also covers changed priorities and legacy imports
        sources = None if link_ids is not None else [x.id for x in self.select(ids)]
        if link_ids is None:
            self.sync_local()
        links = self.store.claim_links(sources, self.s.dl_max_attempts, limit, link_ids, self.s.skip_local)
        self._phase("download", len(links))
        if not links:
            log("No pending downloads.")
            return 0, 0

        sems = {k: threading.BoundedSemaphore(h.max_concurrency) for k, h in self.hosts.items()}
        workers = max(1, workers or self.s.dl_workers)
        self.progress["workers"] = workers
        caps = ", ".join(f"{k}={h.max_concurrency}" for k, h in self.hosts.items()
                         if any(l.host_key == k for l in links))
        log(f"Downloading {len(links)} link(s) with {workers} worker(s); per-host limits: {caps or 'n/a'} "
            f"(real concurrency = min of the two)")

        def run(link) -> Path:
            if self.cancel.is_set():
                raise Cancelled
            host = self.hosts.get(link.host_key)
            if host is None:
                raise ConfigError(f"host {link.host_key!r} no longer in hosts config")
            job = DownloadJob(link.id, link.source, link.item_id, link.url,
                              self.s.download_dir / link.source, link.item_id)
            with sems[host.key]:  # per-host politeness cap
                if self.cancel.is_set():  # may have waited a long time for the slot
                    raise Cancelled
                self.active[link.id] = time.time()
                try:
                    return self.downloader(host).download(job)
                finally:
                    self.active.pop(link.id, None)

        ok = failed = 0
        with ThreadPoolExecutor(workers) as pool:
            futs = {pool.submit(run, l): l for l in links}
            for n, fut in enumerate(as_completed(futs), 1):
                link = futs[fut]
                self.progress["done"] = n
                try:
                    path = fut.result()
                except Cancelled:
                    self.store.release_links([link.id])  # never started: back to pending, attempt refunded
                    self.progress["cancelled"] += 1
                except Exception as exc:  # one bad link must never kill the batch
                    failed += 1
                    self.progress["failed"] += 1
                    self.store.mark_link(link.id, "failed", error=f"{type(exc).__name__}: {exc}")
                    log(f"{n}/{len(links)} FAILED link {link.id} {link.url}: {type(exc).__name__}: {exc}", "ERROR")
                else:
                    ok += 1
                    self.progress["ok"] += 1
                    self.store.mark_link(link.id, "done", saved_path=str(path))
                    log(f"{n}/{len(links)} saved {path}")
        if self.progress["cancelled"]:
            log(f"Stopped: {self.progress['cancelled']} queued link(s) returned to pending")
        log(f"Download batch finished: {ok} ok, {failed} failed")
        return ok, failed

    def download_url(self, url: str, host_key: str | None, prefix: str) -> Path:
        host = self.hosts.get(host_key) if host_key else self.hosts.resolve(url)
        if host is None:
            raise GoblinError(f"No host config matches {url}; pass --host")
        return self.downloader(host).download(
            DownloadJob(0, "adhoc", prefix, url, self.s.download_dir / "adhoc", prefix))

    def import_legacy(self, table: str, source_id: str) -> int:
        if source_id not in self.sources:
            raise ConfigError(f"Unknown source {source_id!r}")
        rows = [r for r in self.store.read_legacy(table) if r.get("id") is not None and r.get("url")]
        self.store.upsert_items(Item(source_id, str(r["id"]), r.get("title") or "", r["url"], r.get("posted_by"),
                                     r.get("category"), r.get("posted_at")) for r in rows)
        for r in rows:
            urls = [u.strip() for u in (r.get("download_links") or "").split(",") if u.strip()]
            if not urls:
                continue  # item stays 'new' and gets re-fetched
            done = r.get("status") == "downloaded"
            entries = [(u, h.key if h else None, "skipped" if not h else "done" if done else "pending")
                       for u in urls for h in [self.hosts.resolve(u)]]
            self.store.save_links(source_id, str(r["id"]), entries)
        self.store.sync_item_statuses()  # legacy 'downloaded' rows -> items.status='downloaded'
        return len(rows)


def build_pipeline(s: Settings) -> Pipeline:
    return Pipeline(s, load_object(s.store)(s), load_sources(*s.source_files), load_hosts(s.hosts_file))


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="automation", description="Scrape listings, collect links, download files.")
    sub = p.add_subparsers(dest="cmd", required=True)

    def cmd(name, help, items=False, refresh=False, dl=False, lw=False, local=False):
        sp = sub.add_parser(name, help=help)
        sp.add_argument("--source", "-s", action="append", help="source id (repeatable); default: all enabled")
        if items:
            sp.add_argument("--items", metavar="SPEC", help="items per source: 50 = first 50, 51-100 = items 51 to 100, "
                            "new:50 = 50 items not in the database yet (default GOBLIN_DEFAULT_ITEMS)")
            sp.add_argument("--source-items", action="append", default=[], metavar="SRC=SPEC",
                            help="per-source override, repeatable: --source-items site_a=20 --source-items site_b=new:50")
        if refresh:
            sp.add_argument("--refresh", action="store_true", help="ignore the HTML cache")
        if local:
            sp.add_argument("--skip-local", action="store_true",
                            help="skip items whose '<id> - <name>' file already exists in the local folders")
            sp.add_argument("--local-dir", action="append", default=[], metavar="[SRC=]FOLDER",
                            help="local folder to check (repeatable; implies --skip-local; default GOBLIN_LOCAL_DIRS)")
        if lw:
            sp.add_argument("--link-workers", type=int, help="parallel item-page fetches (default GOBLIN_LINKS_WORKERS)")
        if dl:
            sp.add_argument("--workers", type=int)
            sp.add_argument("--headed", action="store_true", help="show the browser")
            sp.add_argument("--limit", type=int, help="max links this run")
            sp.add_argument("--reset-failed", action="store_true")

    cmd("scrape", "listings -> items", items=True, refresh=True)
    cmd("links", "item pages -> links", refresh=True, lw=True, local=True)
    cmd("download", "pending links -> files", dl=True, local=True)
    cmd("run", "scrape + links + download", items=True, refresh=True, dl=True, lw=True, local=True)
    one = sub.add_parser("fetch-url", help="download one URL (no DB)")
    one.add_argument("url")
    one.add_argument("--host")
    one.add_argument("--prefix", default="adhoc")
    one.add_argument("--headed", action="store_true")
    sub.add_parser("stats", help="row counts by status")
    ls = sub.add_parser("local-scan", help="index the local folders now and show what matches (no downloads)")
    ls.add_argument("--local-dir", action="append", default=[], metavar="[SRC=]FOLDER")
    sub.add_parser("check", help="validate config files and show what was loaded (sources, hosts, profiles)")
    clr = sub.add_parser("clear", help="delete all rows, keep schema")
    clr.add_argument("--table", action="append")
    clr.add_argument("--yes", action="store_true")
    leg = sub.add_parser("import-legacy", help="import the old single-table schema")
    leg.add_argument("--table", help="legacy table name (default: the --source id)")
    leg.add_argument("--source", required=True)
    return p


def describe_config(s: Settings, pipe) -> str:
    """Human-readable summary; also instantiates every extractor so selector mistakes show up now."""
    from automation.core.base import _gather
    lines = ["Sources:"]
    for sid in pipe.sources:
        pipe.extractor(pipe.sources[sid])  # raises ConfigError on a bad selector block
        src = pipe.sources[sid]
        lines.append(f"  {sid:<20} {'on ' if src.enabled else 'OFF'} {src.extractor:<8} {src.listing_url}")
    lines.append("Hosts (lower priority number = preferred):")
    for key, h in pipe.hosts.items():
        lines.append(f"  {key:<20} {h.downloader:<18} match={list(h.match)} max_concurrency={h.max_concurrency} priority={h.priority}")
    lines.append(f"Local check: {'ON' if s.skip_local else 'off'}; folders: {', '.join(s.local_dirs) or 'none'}")
    lines.append("Config files read:")
    for label, path in (*(("sources", f) for f in s.source_files), ("hosts", s.hosts_file)):
        lines += [f"  [{label}] {f}" for f, _ in _gather(path)]
    return "\n".join(lines)


def cli_items(a, pipe) -> dict[str, ItemSpec] | None:
    """--items (default for all sources) + --source-items overrides -> {source_id: ItemSpec}."""
    if not getattr(a, "items", None) and not getattr(a, "source_items", None):
        return None
    default = parse_items(a.items) if a.items else None
    out = {sid: default for sid in pipe.sources if default}
    for entry in a.source_items:
        sid, eq, spec = entry.partition("=")
        if not eq or sid not in pipe.sources:
            raise ConfigError(f"--source-items expects SRC=SPEC with SRC one of {sorted(pipe.sources)}; got {entry!r}")
        out[sid] = parse_items(spec)
    return out


def main(argv: list[str] | None = None) -> int:
    a = _parser().parse_args(argv)
    s = Settings.from_env()
    s = replace(s, http_refresh=s.http_refresh or getattr(a, "refresh", False),
                dl_headless=s.dl_headless and not getattr(a, "headed", False))
    if getattr(a, "local_dir", None) or getattr(a, "skip_local", False):
        s = replace(s, skip_local=True, local_dirs=tuple(a.local_dir) or s.local_dirs)
    configure_logging(s)
    try:
        pipe, src, failed = build_pipeline(s), getattr(a, "source", None), 0
        if a.cmd in ("scrape", "run"):
            log(f"scraped {pipe.scrape(src, cli_items(a, pipe))} item(s)")
        if a.cmd in ("links", "run"):
            log(f"collected links for {pipe.collect_links(src, workers=a.link_workers)} item(s)")
        if a.cmd in ("download", "run"):
            if a.reset_failed:
                log(f"reset {pipe.store.reset_failed()} failed link(s)")
            failed = pipe.download(src, a.limit, a.workers)[1]
        elif a.cmd == "fetch-url":
            print(pipe.download_url(a.url, a.host, a.prefix))
        elif a.cmd == "local-scan":
            rep = refresh_local_index(s, list(pipe.sources), pipe.store)
            print(describe_report(rep, pipe.store.local_summary()))
        elif a.cmd == "check":
            print(describe_config(s, pipe))
        elif a.cmd == "stats":
            print(json.dumps(pipe.store.stats(), indent=2))
        elif a.cmd == "clear":
            if not a.yes and input(f"Delete ALL rows in {s.db_path}? [y/N] ").lower() != "y":
                return 1
            log(f"cleared: {', '.join(pipe.store.clear(a.table))}")
        elif a.cmd == "import-legacy":
            log(f"imported {pipe.import_legacy(a.table or a.source, a.source)} legacy row(s)")
        return 1 if failed else 0
    except GoblinError as exc:
        log(str(exc), "ERROR")
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
