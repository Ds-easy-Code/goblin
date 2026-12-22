"""Fetch pages with headless Chromium, reusing CurlFetcher's pacing, retries and cache.

Enable with GOBLIN_FETCHER=automation.core.browser_fetcher:BrowserFetcher
"""

from types import SimpleNamespace

from automation.core.sources import CurlFetcher


class _BrowserSession:
    def get(self, url, timeout, allow_redirects=True):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:  # per call: Playwright objects cannot cross threads
            browser = pw.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                resp = page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
                return SimpleNamespace(text=page.content(), status_code=resp.status if resp else 0,
                                       headers=resp.headers if resp else {})
            finally:
                browser.close()

    def close(self):
        pass


class BrowserFetcher(CurlFetcher):
    def __init__(self, s, src) -> None:
        super().__init__(s, src)
        from playwright.sync_api import Error

        self._net_errors += (Error,)

    def _new_session(self):
        return _BrowserSession()
