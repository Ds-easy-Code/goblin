"""Heuristic click/media downloader; per-host selectors and timings come from hosts.json."""

import tempfile
import threading
from pathlib import Path

from automation.core.click_engine import GenericDownloader
from automation.core.base import DownloadError, DownloadJob, HostConfig, Settings
from automation.core.hosts import publish, target_path
from automation.core.safety import guard, require_public

_TUNABLE = ("click_selectors", "media_selectors", "wait_ms", "settle_ms",
            "click_timeout_ms", "max_clicks", "largest_image_fallback")


class GenericBrowserDownloader:
    def __init__(self, s: Settings, host: HostConfig) -> None:
        self.s, self.o = s, host.options
        self.engine = GenericDownloader()
        for key in _TUNABLE:
            if key in self.o:
                value = self.o[key]
                setattr(self.engine, key, tuple(value) if isinstance(value, list) else value)

    def download(self, job: DownloadJob) -> Path:
        from playwright.sync_api import sync_playwright

        require_public(job.url)
        job.out_dir.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as pw, tempfile.TemporaryDirectory(dir=job.out_dir) as tmp:
            browser = pw.chromium.launch(headless=self.s.dl_headless)
            try:
                context = browser.new_context(accept_downloads=True)
                guard(context)
                page = context.new_page()
                out = self.engine.download(context, page, job.url, Path(tmp),
                                           self.o.get("nav_timeout_ms", 45_000), threading.Event())
                if not out.ok:
                    self._snapshot(page, job)
                    raise DownloadError(out.error)
                final = target_path(job, out.path.name, self.o.get("filename", {}))
                return publish(out.path, final, job.link_id)
            finally:
                browser.close()

    def _snapshot(self, page, job: DownloadJob) -> None:
        try:
            folder = self.s.log_dir / "failures"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"{job.source}_{job.item_id}_{job.link_id}.html").write_text(
                page.content()[:500_000], encoding="utf-8")
        except Exception:
            pass
