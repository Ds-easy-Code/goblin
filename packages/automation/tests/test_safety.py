import tempfile
import unittest
from pathlib import Path

from automation.core.base import DownloadError, DownloadJob, FetchError, GoblinError, Item, load_hosts
from automation.core.hosts import target_path
from automation.core.joblock import job_lock
from automation.core.safety import follow, is_public
from automation.core.sources import ForumExtractor
import test_smoke


class Page:
    status_code = 302
    headers = {"Location": "http://127.0.0.1/admin"}


class CriticalFixes(unittest.TestCase):
    def test_login_page_keeps_item_queued(self):
        t = test_smoke.SmokeTest()
        t.setUp()
        t.make_pipe()
        p = t.pipe
        p.store.upsert_items([Item("t", "1", "x", "https://forum.test/topic/1/")])

        class Login:
            def fetch(self, url):
                return "<title>Sign In</title>"

        p.fetcher = p.new_fetcher = lambda src: Login()
        p.collect_links(["t"])
        self.assertEqual(len(p.store.items_needing_links("t")), 1)

    def test_second_download_job_is_refused(self):
        db = Path(tempfile.mkdtemp()) / "a.db"
        with job_lock(db), self.assertRaises(GoblinError):
            with job_lock(db):
                pass
        with job_lock(db):  # released afterwards
            pass

    def test_untrusted_links(self):
        for url in ("http://192.168.1.1/a", "http://127.0.0.1/", "http://[::1]/", "file:///etc/passwd"):
            self.assertFalse(is_public(url), url)
        self.assertTrue(is_public("https://93.184.216.34/a.zip"))
        with self.assertRaises(DownloadError):  # redirect into the local network
            follow(lambda u: Page(), "https://93.184.216.34/a", lambda r: r.status_code)
        job = DownloadJob(1, "s", "1", "u", Path(tempfile.mkdtemp()), "1")
        with self.assertRaises(DownloadError):
            target_path(job, "setup.exe", {})
        self.assertEqual(target_path(job, "a.zip", {}).suffix, ".zip")
        hosts = load_hosts(Path(__file__).parents[3] / "config/hosts.json")
        self.assertIsNone(hosts.resolve("https://youtube.com/watch"))
