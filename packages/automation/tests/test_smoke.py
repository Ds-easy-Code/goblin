"""Offline end-to-end test. Also demonstrates the .env extension points: the fetcher and
downloader below are swapped in purely via GOBLIN_FETCHER / GOBLIN_DOWNLOADERS."""

import json
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path

from automation.core.base import ConfigError, FetchError, ItemSpec, Settings, load_hosts, load_sources, parse_items
from automation.core.localfiles import parse_local_dirs, scan_local
from automation.core.runner import build_pipeline

FORUM_PROFILE = {'extractor': 'forum',
 'page_param': 'page',
 'block_markers': ['just a moment',
                   'checking your browser',
                   'cf-chl',
                   'challenge-platform',
                   'attention required'],
 'id_regex': '/topic/(\\d+)(?:-|/|$)',
 'exclude_same_host': True,
 'exclude_hosts': [],
 'selectors': {'category': ['h1.page-title'],
               'category_canonical_regex': '/forum/\\d+-([^/?#]+)',
               'rows': ['li.row', 'tr.row', 'li[data-rowid]', 'tr[data-rowid]'],
               'rows_fallback': ['ol.row-list > li', 'table.row-table tr'],
               'topic_link': ["a[href*='/topic/']",
                              "a[href*='/topics/']",
                              "a[href*='/thread/']",
                              "a[href*='/threads/']"],
               'author': ['.author',
                          "[data-action='viewMember']",
                          "a[href*='/profile/']",
                          "a[href*='/user/']",
                          '.row-sub meta'],
               'time': 'time',
               'post_content': ["article.cPost [data-role='commentContent']",
                                "[data-role='commentContent']"]}}

LISTING = """
<h1 class="page-title">Sample Category</h1>
<ol class="row-list">
 <li class="row"><a href="/topic/101-first/">First</a>
   <a href="/profile/1-bob/">Bob</a><time datetime="2026-12-01T10:00:00Z"></time></li>
 <li class="row"><a href="/topic/102-second/">Second</a>
   <a href="/profile/2-amy/">Amy</a><time datetime="2026-12-02T10:00:00Z"></time></li>
</ol>"""

TOPIC = """
<article class="cPost"><div data-role="commentContent">
  <a href="https://filehost.test/d/{n}">dl</a>
  <a href="https://other.test/x/{n}">other</a>
  <a href="https://forum.test/topic/1">internal</a>
</div></article>"""

PAGES = {
    "https://forum.test/list": LISTING,
    "https://forum.test/topic/101-first/": TOPIC.format(n=101),
    "https://forum.test/topic/102-second/": TOPIC.format(n=102),
}
FAIL_ON = {"https://filehost.test/d/102"}


class FakeFetcher:
    def __init__(self, settings, source):
        pass

    def fetch(self, url):
        if url.startswith("https://forum.test/list") and "page=2" in url:
            return "<html></html>"
        try:
            return PAGES[url]
        except KeyError:
            raise FetchError(url)


class FakeDownloader:
    def __init__(self, settings, host):
        pass

    def download(self, job):
        if job.url in FAIL_ON:
            raise RuntimeError("boom")
        job.out_dir.mkdir(parents=True, exist_ok=True)
        p = job.out_dir / f"{job.prefix} - fake.zip"
        p.write_bytes(b"PK")
        return p


class PagedFetcher:
    """Serves a distinct 2-item listing per (site, page) and records every URL it is asked for."""
    urls: list[str] = []

    def __init__(self, settings, source):
        pass

    def fetch(self, url):
        PagedFetcher.urls.append(url)
        m = re.search(r"page=(\d+)", url)
        base = (2 if "forum2.test" in url else 1) * 1000 + (int(m.group(1)) if m else 1) * 10
        rows = "".join(f'<li class="row"><a href="/topic/{base + k}-x/">T{base + k}</a></li>' for k in (1, 2))
        return f'<h1 class="page-title">L</h1><ol class="row-list">{rows}</ol>'


class SlowFetcher:
    """Tracks concurrency and proves no fetcher instance is ever used by two threads at once."""
    live = peak = 0
    overlap = False
    lock = threading.Lock()

    def __init__(self, settings, source):
        self.busy = False

    def fetch(self, url):
        cls = SlowFetcher
        if self.busy:
            cls.overlap = True
        self.busy = True
        with cls.lock:
            cls.live += 1
            cls.peak = max(cls.peak, cls.live)
        time.sleep(0.2)
        with cls.lock:
            cls.live -= 1
        self.busy = False
        return TOPIC.format(n=url.rstrip("/").rsplit("/", 1)[-1].split("-")[0])


class SmokeTest(unittest.TestCase):
    def setUp(self):
        self.make_pipe()

    def make_pipe(self, extra=None, hosts=None, two_sources=False):
        self.tmp = Path(tempfile.mkdtemp())
        cfg = self.tmp / "config"
        cfg.mkdir()
        sources = {"t": {"profile": "forum", "listing_url": "https://forum.test/list"}}
        if two_sources:
            sources["u"] = {"profile": "forum", "listing_url": "https://forum2.test/list"}
        (cfg / "sources.json").write_text(json.dumps({"profiles": {"forum": FORUM_PROFILE}, "sources": sources}))
        (cfg / "hosts.json").write_text(json.dumps({"hosts": hosts or {
            "mu": {"match": ["filehost"], "downloader": "fake", "max_concurrency": 2}}}))
        env = {
            "GOBLIN_FETCHER": "test_smoke:FakeFetcher",
            "GOBLIN_DOWNLOADERS": "fake=test_smoke:FakeDownloader",
            "GOBLIN_DL_MAX_ATTEMPTS": "2",
            **(extra or {}),
        }
        self.pipe = build_pipeline(Settings.from_env(env, root=self.tmp))

    def test_full_flow(self):
        p = self.pipe
        self.assertEqual(p.scrape(["t"], 25), 2)             # page 2 is empty -> stops at the end of the listing
        self.assertEqual(p.collect_links(["t"]), 2)
        self.assertEqual(p.collect_links(["t"]), 0)            # idempotent
        s = p.store.stats()["links"]
        self.assertEqual(s["t:pending"], 2)                    # filehost links
        self.assertEqual(s["t:skipped"], 2)                    # other.test links kept, not lost

        self.assertEqual(p.download(["t"]), (1, 1))
        self.assertEqual(self._item_status(), {"101": "downloaded", "102": "links_fetched"})
        self.assertEqual(p.download(["t"]), (0, 1))            # done link not re-downloaded; failed retried
        self.assertEqual(p.download(["t"]), (0, 0))            # attempts exhausted (max 2)
        self.assertTrue((self.tmp / "data/outputs/automation/downloads/t/101 - fake.zip").exists())

        self.assertEqual(p.store.reset_failed(), 1)
        self.assertEqual(p.download(["t"]), (0, 1))

        items = p.store.items_needing_links("t")
        self.assertEqual(items, [])
        self.assertEqual(sorted(p.store.clear()), ["items", "links", "local_files"])  # the local index is derived data

    def test_parallel_link_collection(self):
        import importlib
        from automation.core.base import Item
        SlowFetcher = importlib.import_module("test_smoke").SlowFetcher  # the copy the pipeline loads (not __main__'s)
        SlowFetcher.live = SlowFetcher.peak = 0
        SlowFetcher.overlap = False
        self.make_pipe({"GOBLIN_FETCHER": "test_smoke:SlowFetcher", "GOBLIN_LINKS_WORKERS": "3",
                        "GOBLIN_HTTP_MIN_DELAY": "0", "GOBLIN_HTTP_MAX_DELAY": "0"})
        p = self.pipe
        p.store.upsert_items(Item("t", str(i), f"T{i}", f"https://forum.test/topic/{i}-x/") for i in range(200, 206))
        p.cancel.set()
        self.assertEqual(p.collect_links(["t"]), 0)               # Stop honoured: nothing fetched, items stay 'new'
        self.assertEqual(len(p.store.items_needing_links("t")), 6)
        p.cancel.clear()
        t0 = time.monotonic()
        self.assertEqual(p.collect_links(["t"]), 6)
        took = time.monotonic() - t0
        self.assertEqual(SlowFetcher.peak, 3)                     # really ran 3 at a time
        self.assertFalse(SlowFetcher.overlap)                     # ...each on its own fetcher
        self.assertLess(took, 0.2 * 6 * 0.8)                      # clearly faster than serial (1.2s)
        self.assertEqual(p.progress["done"], 6)
        self.assertEqual(p.store.items_needing_links("t"), [])
        self.assertEqual(p.store.stats()["links"]["t:pending"], 6)

    def test_host_priority(self):
        import importlib
        from automation.core.base import Item
        m = importlib.import_module("test_smoke")
        box = '<article class="cPost"><div data-role="commentContent">{}</div></article>'
        a = lambda u: f'<a href="{u}">x</a>'
        m.PAGES["https://forum.test/topic/301-both/"] = box.format(a("https://other.test/x/301") + a("https://filehost.test/d/301"))
        m.PAGES["https://forum.test/topic/302-cf-only/"] = box.format(a("https://other.test/x/302"))
        self.make_pipe(hosts={
            "mu": {"match": ["filehost"], "downloader": "fake", "priority": 1},
            "cf": {"match": ["other.test"], "downloader": "fake", "priority": 2}})
        p = self.pipe
        p.store.upsert_items([Item("t", "301", "Both", "https://forum.test/topic/301-both/"),
                              Item("t", "302", "CF only", "https://forum.test/topic/302-cf-only/")])
        self.assertEqual(p.collect_links(["t"]), 2)

        def links():
            with p.store._conn() as c:
                return {(r["item_id"], r["host_key"]): r["status"] for r in c.execute("SELECT * FROM links")}
        self.assertEqual(links(), {("301", "cf"): "standby", ("301", "mu"): "pending", ("302", "cf"): "pending"})

        self.assertEqual(p.download(["t"]), (2, 0))                 # 301 via filehost, 302 falls back to the fallback host
        self.assertEqual(links(), {("301", "cf"): "standby", ("301", "mu"): "done", ("302", "cf"): "done"})
        self.assertEqual(self._item_status(), {"301": "downloaded", "302": "downloaded"})  # standby is ignored
        self.assertEqual(p.download(["t"]), (0, 0))                 # standby never downloaded
        self.assertEqual(sorted(f.name for f in (self.tmp / "data/outputs/automation/downloads/t").iterdir()), ["301 - fake.zip", "302 - fake.zip"])

    def test_item_specs(self):
        self.assertEqual(parse_items("50"), ItemSpec(1, 50, False))
        self.assertEqual(parse_items(7), ItemSpec(1, 7, False))
        self.assertEqual(parse_items(" 51 - 100 "), ItemSpec(51, 100, False))
        self.assertEqual(parse_items("NEW:30"), ItemSpec(1, 30, True))
        self.assertEqual(parse_items(ItemSpec(2, 3)), ItemSpec(2, 3))
        self.assertEqual(parse_items("51-100").count, 50)
        for bad in ("", "0", "abc", "5-2", "2-", "-3", "1,4", "new:", "new:5-9", "new:0", "5001", "1-9999"):
            with self.assertRaises(ConfigError, msg=bad):
                parse_items(bad)
        self.assertEqual(str(parse_items("50")), "first 50 item(s)")
        self.assertEqual(str(parse_items("51-100")), "items 51-100")
        self.assertEqual(str(parse_items("new:9")), "9 new item(s)")

    def _paged_pipe(self, extra=None):
        import importlib
        PF = importlib.import_module("test_smoke").PagedFetcher  # the copy the pipeline loads
        self.make_pipe({"GOBLIN_FETCHER": "test_smoke:PagedFetcher", "GOBLIN_HTTP_MIN_DELAY": "0",
                        **(extra or {})}, two_sources=True)
        PF.urls.clear()
        return self.pipe, PF

    @staticmethod
    def _pages_of(urls, host):
        return [int((re.search(r"page=(\d+)", u) or [0, 1])[1]) for u in urls if host in u]

    def test_item_count_window(self):
        p, PF = self._paged_pipe()                  # every listing page holds exactly 2 items
        self.assertEqual(p.scrape(["t"], 5), 5)     # first 5 items -> pages 1,2,3 (6 items fetched, 5 kept)
        self.assertEqual(self._pages_of(PF.urls, "forum.test"), [1, 2, 3])
        self.assertEqual(p.store.stats()["items"]["t:new"], 5)
        PF.urls.clear()
        self.assertEqual(p.scrape(["u"], "7-9"), 3)  # items 7..9: probe page 1, JUMP to page 4, then page 5
        self.assertEqual(self._pages_of(PF.urls, "forum2.test"), [1, 4, 5])
        with p.store._conn() as c:
            ids = sorted(r[0] for r in c.execute("SELECT item_id FROM items WHERE source='u'"))
        self.assertEqual(ids, ["2041", "2042", "2051"])  # items 7,8 sit on page 4, item 9 on page 5

    def test_item_count_per_source_and_progress(self):
        p, PF = self._paged_pipe({"GOBLIN_DEFAULT_ITEMS": "2"})
        self.assertEqual(p.scrape(None, {"t": parse_items("2"), "u": parse_items("3")}), 5)
        self.assertEqual(self._pages_of(PF.urls, "forum.test"), [1])        # 2 items = 1 page
        self.assertEqual(self._pages_of(PF.urls, "forum2.test"), [1, 2])    # 3 items = 2 pages
        self.assertEqual((p.progress["done"], p.progress["total"]), (5, 5))  # progress counts items, not pages
        PF.urls.clear()
        p.scrape(None, {"u": parse_items("4")})                              # t missing from mapping -> default (2)
        self.assertEqual(self._pages_of(PF.urls, "forum.test"), [1])
        self.assertEqual(self._pages_of(PF.urls, "forum2.test"), [1, 2])

    def test_item_count_new_only_and_scan_cap(self):
        p, PF = self._paged_pipe({"GOBLIN_MAX_SCAN_PAGES": "4"})
        from automation.core.base import Item
        # site t listing: page n holds ids 1000+10n+1 and +2.  Pretend we already have 3 of them.
        p.store.upsert_items(Item("t", i, f"old{i}", f"https://forum.test/topic/{i}-x/") for i in ("1011", "1012", "1021"))
        self.assertEqual(p.scrape(["t"], "new:3"), 3)
        self.assertEqual(self._pages_of(PF.urls, "forum.test"), [1, 2, 3])   # walked past the known items
        with p.store._conn() as c:
            ids = sorted(r[0] for r in c.execute("SELECT item_id FROM items WHERE source='t'"))
        self.assertEqual(ids, ["1011", "1012", "1021", "1022", "1031", "1032"])
        # safety cap: new:100 on an endless listing stops after GOBLIN_MAX_SCAN_PAGES (=4) pages
        PF.urls.clear()
        got = p.scrape(["u"], "new:100")
        self.assertEqual(self._pages_of(PF.urls, "forum2.test"), [1, 2, 3, 4])
        self.assertEqual(got, 8)

    def test_cli_and_ui_item_options(self):
        from automation.core.runner import _parser, cli_items
        from automation.web import server as ui
        self.make_pipe(two_sources=True)
        a = _parser().parse_args(["scrape", "--items", "20", "--source-items", "u=51-100"])
        self.assertEqual(cli_items(a, self.pipe), {"t": ItemSpec(1, 20), "u": ItemSpec(51, 100)})
        a = _parser().parse_args(["scrape", "--source-items", "u=new:5"])
        self.assertEqual(cli_items(a, self.pipe), {"u": ItemSpec(1, 5, True)})
        self.assertIsNone(cli_items(_parser().parse_args(["scrape"]), self.pipe))
        with self.assertRaises(ConfigError):
            cli_items(_parser().parse_args(["scrape", "--source-items", "nope=2"]), self.pipe)
        # UI server: {source: spec}; blank = default; scalar applies to all; bad spec -> ConfigError (HTTP 400)
        self.assertEqual(ui.App._items({"t": "51-100", "u": "  "}, ["t", "u"]), {"t": ItemSpec(51, 100)})
        self.assertEqual(ui.App._items("30", ["t", "u"]), {"t": ItemSpec(1, 30), "u": ItemSpec(1, 30)})
        self.assertIsNone(ui.App._items({}, ["t"]))
        self.assertIsNone(ui.App._items(None, ["t"]))
        with self.assertRaises(ConfigError):
            ui.App._items({"t": "9-2"}, ["t"])

    def _local_folders(self):
        d = Path(tempfile.mkdtemp())
        a, b = d / "a", d / "b"
        (a / "sub").mkdir(parents=True)
        b.mkdir()
        (a / "101 - x.zip").write_bytes(b"PK")             # matches item 101
        (a / "sub" / "999 - nested.zip").write_bytes(b"PK")  # found in a sub-folder; id not in the database
        (b / "102 - y.zip.part").write_bytes(b"PK")        # unfinished download -> ignored
        (b / "103 - empty.zip").write_bytes(b"")            # empty -> ignored
        (b / "random notes.txt").write_text("x")            # not "<id> - <name>" -> ignored
        (b / "Thumbs.db").write_bytes(b"x")                 # OS noise -> not even counted
        return d, a, b

    def test_local_scan_and_dir_parsing(self):
        d, a, b = self._local_folders()
        rep = scan_local([(None, a), (None, b), (None, d / "missing"), (None, a)])  # same folder twice
        self.assertEqual(sorted(r[1] for r in rep.rows), ["101", "999"])
        self.assertEqual((rep.partial, rep.empty, rep.unmatched), (1, 1, 1))
        self.assertEqual(rep.samples, ["random notes.txt"])
        self.assertEqual([f.exists for f in rep.folders], [True, True, False, True])
        self.assertEqual(rep.folders[0].files, 2)
        got = parse_local_dirs(['t=/x', ' "/y" ', "# note", "", "nope=/z", "/y"], ["t"], Path("/root"))
        self.assertEqual(got, [("t", Path("/x")), (None, Path("/y")), (None, Path("/root/nope=/z"))])  # dupes/blank dropped

    def test_local_skip_checkbox_semantics(self):
        from dataclasses import replace
        from automation.core.runner import build_pipeline
        d, a, b = self._local_folders()
        dirs = (str(a), str(b))
        # ON from the start: item 101 is on disk, so its page is never fetched
        self.make_pipe({"GOBLIN_SKIP_LOCAL": "true", "GOBLIN_LOCAL_DIRS": ",".join(dirs)})
        p = self.pipe
        p.scrape(["t"], 2)                                    # items 101, 102
        self.assertEqual(p.collect_links(["t"]), 1)           # only 102 fetched
        self.assertEqual(p.store.stats()["items"], {"t:on_disk": 1, "t:links_fetched": 1})   # 101 is marked on_disk
        self.assertEqual(p.store.list_items(status="on_disk")[1][0]["item_id"], "101")    # UI filter + badge data
        self.assertEqual(p.store.list_items(status="on_disk")[1][0]["local_files"], 1)
        # OFF: nothing is checked, 101 is collected like any other item
        off = build_pipeline(replace(p.s, skip_local=False))
        self.assertEqual(off.collect_links(["t"]), 1)
        self.assertEqual(off.store.stats()["items"], {"t:links_fetched": 2})
        # downloads: ON skips 101's link, OFF would take it, explicit retry (link_ids) always wins
        on = build_pipeline(replace(p.s, skip_local=True))
        self.assertEqual(on.download(["t"]), (0, 1))          # only 102 (which fails in this fake) was attempted
        with on.store._conn() as c:
            st = {r["item_id"]: r["status"] for r in c.execute("SELECT item_id, status FROM links WHERE host_key IS NOT NULL")}
        self.assertEqual(st, {"101": "pending", "102": "failed"})
        lid = on.store.item_link_ids("t", "101")
        self.assertEqual(on.download(["t"], link_ids=lid), (1, 0))   # explicit request ignores the local check
        # per-source folders: an index row owned by another source must not hide this source's item
        from automation.core.base import Item
        p.store.upsert_items([Item("t", "555", "T555", "https://forum.test/topic/555-x/")])   # status 'new'
        p.store.replace_local_files([("/x/555 - f.zip", "555", "other_source", "f.zip", 2, 1.0)])
        self.assertEqual([i.item_id for i in p.store.items_needing_links("t", skip_local=True)], ["555"])
        p.store.replace_local_files([("/x/555 - f.zip", "555", "t", "f.zip", 2, 1.0)])
        self.assertEqual(p.store.items_needing_links("t", skip_local=True), [])
        p.store.replace_local_files([("/x/555 - f.zip", "555", None, "f.zip", 2, 1.0)])     # unmapped folder: any source
        self.assertEqual(p.store.items_needing_links("t", skip_local=True), [])

    def test_local_check_ui_server(self):
        from automation.web import server as ui
        d, a, b = self._local_folders()
        self.make_pipe()
        app = ui.App(Settings.from_env({}, root=self.tmp), self.pipe.store, None, set())
        with self.assertRaises(ValueError):                                    # ticked but no folders anywhere
            app.run({"kind": "links", "sources": ["t"], "skip_local": True, "local_dirs": []})
        rep = app.local_scan({"dirs": [str(a), str(b), "t=" + str(d / "nowhere")]})
        self.assertEqual((rep["files"], rep["partial"], rep["empty"], rep["unmatched"]), (2, 1, 1, 1))
        self.assertEqual([f["exists"] for f in rep["folders"]], [True, True, False])
        self.assertIn("items_matched", rep)

    def test_on_disk_status_follows_the_folders(self):
        d, a, b = self._local_folders()
        self.make_pipe({"GOBLIN_LOCAL_DIRS": f"{a},{b}"})
        p = self.pipe
        self.assertEqual(p.scrape(["t"], 2), 2)                 # items 101, 102
        self.assertEqual(p.store.stats()["items"], {"t:new": 2})  # nothing scanned yet
        # a scan marks 101 (its file is in folder a) even though "skip" is off
        refresh = __import__("automation.core.localfiles", fromlist=["x"]).refresh_local_index
        refresh(p.s, ["t"], p.store)
        self.assertEqual(self._item_status(), {"101": "on_disk", "102": "new"})
        # a file that disappears puts the item back; with links already fetched it is links_fetched, not new
        p.collect_links(["t"])                                   # skip off: both items fetched
        self.assertEqual(self._item_status(), {"101": "links_fetched", "102": "links_fetched"})
        refresh(p.s, ["t"], p.store)
        self.assertEqual(self._item_status(), {"101": "on_disk", "102": "links_fetched"})
        (a / "101 - x.zip").unlink()
        refresh(p.s, ["t"], p.store)
        self.assertEqual(self._item_status(), {"101": "links_fetched", "102": "links_fetched"})
        # items scraped AFTER a scan are marked right away
        (a / "103 - z.zip").write_bytes(b"PK")
        refresh(p.s, ["t"], p.store)
        from automation.core.base import Item
        p.store.upsert_items([Item("t", "103", "T103", "https://forum.test/topic/103-x/")])
        self.assertEqual(p.store.mark_on_disk(), 1)
        self.assertEqual(self._item_status()["103"], "on_disk")

    def _ui_app(self, env_lines=()):
        from automation.web import server as ui
        self.make_pipe()
        (self.tmp / ".env").write_text("\n".join(env_lines))
        return ui.App(Settings.from_env({}, root=self.tmp), self.pipe.store, None, set())

    def test_ui_changes_are_written_to_env_only(self):
        from shared import envfile
        app = self._ui_app(["# my notes", "GOBLIN_DL_WORKERS=1", "GOBLIN_LOG_LEVEL=DEBUG"])
        d, a, b = self._local_folders()
        r = app.save_settings({"sources": ["t", "bogus"], "items": {"t": "new:5", "bogus": "7"}, "limit": 9,
                               "workers": 4, "link_workers": 2, "headed": True, "refresh": True,
                               "skip_local": True, "local_dirs": [str(a), "t=" + str(b)]})["settings"]
        env = envfile.read(self.tmp)
        self.assertEqual(env["GOBLIN_DL_WORKERS"], "4")                     # edited in place
        self.assertEqual(env["GOBLIN_LOG_LEVEL"], "DEBUG")                  # untouched keys survive
        self.assertEqual(env["GOBLIN_SELECTED_SOURCES"], "t")               # unknown source dropped
        self.assertEqual(env["GOBLIN_SOURCE_ITEMS"], "t=new:5")
        self.assertEqual((env["GOBLIN_MAX_LINKS"], env["GOBLIN_DL_HEADLESS"], env["GOBLIN_HTTP_REFRESH"]), ("9", "false", "true"))
        self.assertEqual(env["GOBLIN_LOCAL_DIRS"], f"{a},t={b}")
        self.assertIn("# my notes", (self.tmp / ".env").read_text())        # comments survive
        # what the UI reads back is what .env holds
        self.assertEqual((r["workers"], r["link_workers"], r["headed"], r["refresh"], r["max_links"]), (4, 2, True, True, 9))
        self.assertEqual((r["selected_sources"], r["source_items"], r["local_dirs"]), (["t"], {"t": "new:5"}, [str(a), "t=" + str(b)]))
        # the pipeline falls back to the saved per-source spec and selection
        s = app.settings()
        pipe = build_pipeline(s)
        self.assertEqual(pipe.item_spec(pipe.sources["t"], None), ItemSpec(1, 5, True))
        self.assertEqual([x.id for x in pipe.select(None)], ["t"])
        # invalid input is rejected and writes nothing
        before = (self.tmp / ".env").read_text()
        with self.assertRaises(ConfigError):
            app.save_settings({"items": {"t": "9-2"}})
        with self.assertRaises(ValueError):
            app.save_settings({"local_dirs": ["D:\\a,b"]})
        self.assertEqual((self.tmp / ".env").read_text(), before)

    def test_ui_run_reads_settings_back_from_env(self):
        app = self._ui_app(["GOBLIN_FETCHER=test_smoke:FakeFetcher", "GOBLIN_DOWNLOADERS=fake=test_smoke:FakeDownloader"])
        app.run({"kind": "scrape", "sources": ["t"], "items": {"t": "2"}})
        for _ in range(100):
            if not app.jobs.running:
                break
            time.sleep(0.05)
        self.assertIsNone(app.jobs.job["error"])
        self.assertEqual(app.jobs.job["result"], {"scraped": 2})
        self.assertIn("GOBLIN_SOURCE_ITEMS=t=2", (self.tmp / ".env").read_text())
        # hand-editing .env takes effect on the next read too (no cached copy of the settings)
        (self.tmp / ".env").write_text("GOBLIN_DL_WORKERS=7\n")
        self.assertEqual(app.settings_view()["workers"], 7)

    def test_review_fixes(self):
        from shared import envfile
        d = Path(tempfile.mkdtemp())
        (d / ".env").write_text("GOBLIN_DL_WORKERS=1\n# c\nGOBLIN_DL_WORKERS=2\n")   # duplicate key
        envfile.update(d, {"GOBLIN_DL_WORKERS": "9"})
        self.assertEqual(envfile.read(d)["GOBLIN_DL_WORKERS"], "9")                    # the last one must not win
        cfg = d / "s.json"
        cfg.write_text(json.dumps({"profiles": {"f": FORUM_PROFILE},
                                   "sources": {"../escape": {"profile": "f", "listing_url": "https://x.test/"}}}))
        with self.assertRaises(ConfigError):
            load_sources(cfg)                                                           # ids become folder names
        from automation.web import server as ui
        import sys
        old = sys.argv
        try:
            sys.argv = ["ui.py", "--host", "0.0.0.0", "--no-browser"]
            self.assertEqual(ui.main(), 2)                                              # no login => loopback only
        finally:
            sys.argv = old

    def test_ui_page_keeps_nothing_in_the_browser(self):
        html = (Path(__file__).parents[1] / "src/automation/web/index.html").read_text(encoding="utf-8")
        for banned in ("localStorage", "sessionStorage", "indexedDB", "document.cookie"):
            self.assertNotIn(banned, html)

    def _write(self, folder: Path, name: str, data: dict) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        p = folder / name
        p.write_text(json.dumps(data))
        return p

    def test_config_profiles_include_and_folders(self):
        d = Path(tempfile.mkdtemp())
        # 1) profile + per-source override; Referer derived from the listing URL; nested objects merge
        main = self._write(d, "sources.json", {
            "profiles": {"base": FORUM_PROFILE,
                         "slow": {"profile": "base", "headers": {"X-Test": "1"}, "page_param": "p"}},
            "sources": {"a": {"profile": "slow", "listing_url": "https://a.test/x/?s=1"},
                        "b": {"profile": "base", "listing_url": "https://b.test/y", "enabled": False,
                              "headers": {"Referer": "https://custom.test/"}}}})
        src = load_sources(main)
        self.assertEqual(src["a"].headers, {"X-Test": "1", "Referer": "https://a.test/"})
        self.assertEqual(src["a"].raw["page_param"], "p")                       # profile chain: slow overrides base
        self.assertEqual(src["a"].raw["selectors"], FORUM_PROFILE["selectors"])  # inherited from base
        self.assertEqual(src["b"].headers["Referer"], "https://custom.test/")   # explicit value wins
        self.assertFalse(src["b"].enabled)
        # 2) one file per site, pulled in by "include"; profile defined in the main file is usable there
        self._write(d / "sites", "c.json", {"sources": {"c": {"profile": "base", "listing_url": "https://c.test/"}}})
        self._write(d / "sites", "d.json", {"sources": {"d": {"profile": "base", "listing_url": "https://d.test/"}}})
        inc = self._write(d, "with_include.json", {"include": ["sites/*.json"], "profiles": {"base": FORUM_PROFILE}})
        self.assertEqual(sorted(load_sources(inc)), ["c", "d"])
        # 3) a whole folder of files
        self.assertEqual(sorted(load_sources(self._folder_with_profile(d))), ["c", "d"])
        # 4) hosts use the same machinery
        hosts = self._write(d, "hosts.json", {"profiles": {"clicker": {"downloader": "fake", "max_concurrency": 4}},
                                              "hosts": {"h1": {"profile": "clicker", "match": ["h1.test"]},
                                                        "h2": {"profile": "clicker", "match": ["h2.test"], "priority": 2}}})
        reg = load_hosts(hosts)
        self.assertEqual((reg.get("h1").max_concurrency, reg.get("h2").priority), (4, 2))

    def _folder_with_profile(self, d: Path) -> Path:
        f = d / "folder"
        self._write(f, "00-profiles.json", {"profiles": {"base": FORUM_PROFILE}})
        self._write(f, "c.json", {"sources": {"c": {"profile": "base", "listing_url": "https://c.test/"}}})
        self._write(f, "d.json", {"sources": {"d": {"profile": "base", "listing_url": "https://d.test/"}}})
        return f

    def test_config_errors_are_clear(self):
        d = Path(tempfile.mkdtemp())
        def src(name, data):
            return self._write(d, name, data)
        with self.assertRaisesRegex(ConfigError, "unknown profile 'nope'"):
            load_sources(src("1.json", {"sources": {"a": {"profile": "nope", "listing_url": "https://a.test/"}}}))
        with self.assertRaisesRegex(ConfigError, "profile loop"):
            load_sources(src("2.json", {"profiles": {"x": {"profile": "y"}, "y": {"profile": "x"}},
                                        "sources": {"a": {"profile": "x", "listing_url": "https://a.test/"}}}))
        with self.assertRaisesRegex(ConfigError, "needs 'extractor' and 'listing_url'"):
            load_sources(src("3.json", {"sources": {"a": {"listing_url": "https://a.test/"}}}))
        one = {"sources": {"a": {"extractor": "forum", "listing_url": "https://a.test/"}}}
        src("4a.json", one)
        dup = src("4b.json", {**one, "include": ["4a.json"]})
        with self.assertRaisesRegex(ConfigError, "defined twice"):
            load_sources(dup)
        with self.assertRaisesRegex(ConfigError, "included file not found"):
            load_sources(src("5.json", {**one, "include": ["missing.json"]}))
        with self.assertRaisesRegex(ConfigError, "Config not found"):
            load_sources(d / "nope.json")
        empty = d / "empty"
        empty.mkdir()
        with self.assertRaisesRegex(ConfigError, "non-empty"):
            load_sources(empty)

    def test_check_command_and_legacy_default(self):
        from automation.core.runner import _parser, describe_config
        self.make_pipe(two_sources=True)
        s = Settings.from_env({}, root=self.tmp)
        out = describe_config(s, self.pipe)
        self.assertIn("forum2.test/list", out)
        self.assertIn("max_concurrency=2", out)
        self.assertIn("sources.json", out)
        self.assertIsNone(_parser().parse_args(["import-legacy", "--source", "t"]).table)  # no hardcoded site name

    def _item_status(self):
        with self.pipe.store._conn() as c:
            return {r["item_id"]: r["status"] for r in c.execute("SELECT item_id, status FROM items")}

    def test_extraction_details(self):
        p = self.pipe
        p.scrape(["t"], 2)
        with p.store._conn() as c:
            row = c.execute("SELECT * FROM items WHERE item_id='101'").fetchone()
        self.assertEqual((row["title"], row["category"], row["posted_at"]),
                         ("First", "Sample Category", "2026-12-01 10:00:00"))


if __name__ == "__main__":
    unittest.main()
