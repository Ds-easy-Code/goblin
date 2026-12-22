import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from shared import envfile
from automation import jobs as automation_jobs
from automation.core import listings
from shared.plugin import JobContext
from automation.core.base import DownloadJob, Settings, load_sources
from automation.core.hosts import publish, target_path, temp_path

ROOT = Path(__file__).parents[3]  # the project root, where config/ lives


class MergeFixes(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        (self.root / "config/local").mkdir(parents=True)
        shutil.copy(ROOT / "config/hosts.json", self.root / "config")

    def settings(self):
        return Settings.from_env(envfile.merged_env(self.root), root=self.root)

    def test_same_name_downloads_do_not_overwrite(self):
        jobs = [DownloadJob(n, "s", "9", "u", self.root, "9") for n in (1, 2)]
        finals = [target_path(j, "v.mp4", {}) for j in jobs]
        temps = [temp_path(f) for f in finals]
        self.assertNotEqual(*temps)
        for tmp, data in zip(temps, (b"one", b"two")):
            tmp.write_bytes(data)
        saved = [publish(t, f, j.link_id) for t, f, j in zip(temps, finals, jobs)]
        self.assertEqual([p.read_bytes() for p in saved], [b"one", b"two"])

    def test_desktop_url_leaves_user_config_intact(self):
        mine = self.root / "config/local/sources.json"
        text = json.dumps({"profiles": {"forum": listings.IPS_PROFILE},
                           "sources": {"cat": {"profile": "forum", "listing_url": "https://y.test/f"}}})
        mine.write_text(text)
        envfile.update(self.root, {"GOBLIN_SOURCES_FILE": "config/local/sources.json"})
        sid = listings.add("https://x.test/forum/cat/", self.root)
        self.assertEqual(sid, "cat-2")  # no clash with the user's id
        self.assertEqual(set(load_sources(*self.settings().source_files)), {"cat", "cat-2"})
        self.assertEqual(mine.read_text(), text)
        self.assertEqual(self.settings().sources_file, mine.resolve())
        listings.save({}, self.root)
        self.assertEqual(set(load_sources(*self.settings().source_files)), {"cat"})

    def test_dashboard_selection_does_not_hide_desktop_urls(self):
        for name in ("1-old", "2-new"):
            listings.add(f"https://x.test/forum/{name}/", self.root)
        envfile.update(self.root, {"GOBLIN_SELECTED_SOURCES": "1-old"})
        seen = []
        ctx = JobContext(seen.append)
        with mock.patch.object(automation_jobs.Settings, "from_env", return_value=self.settings()):
            automation_jobs.DOWNLOAD.run(ctx)
        self.assertIn("Sources: 1-old, 2-new", seen)


if __name__ == "__main__":
    unittest.main()


class LegacyNames(unittest.TestCase):
    def test_extension_points_written_by_the_old_layout_still_load(self):
        from automation.core.base import SqliteStore, load_object
        from automation.core.sources import CurlFetcher

        self.assertIs(load_object("goblin.pipeline.core:SqliteStore"), SqliteStore)
        self.assertIs(load_object("goblin.pipeline.sources:CurlFetcher"), CurlFetcher)
        self.assertIs(load_object("core:SqliteStore"), SqliteStore)
