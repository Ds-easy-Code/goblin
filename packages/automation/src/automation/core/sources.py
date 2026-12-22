"""Fetching + extraction.

CurlFetcher    contract: __init__(settings, source); fetch(url) -> html
ForumExtractor contract: __init__(source); page_url(n); parse_listing(html, url) -> [Item];
               parse_links(html, url) -> [str].  All selectors come from sources.json.
"""

import hashlib
import os
import random
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from automation.core.base import (ConfigError, FetchError, Item, NotFoundError, Settings, SourceConfig, log)

DEFAULT_MARKERS = ("just a moment", "checking your browser", "cf-chl", "challenge-platform", "attention required")


class CurlFetcher:
    """Paced, retrying, fingerprint-rotating, disk-cached GETs."""

    def __init__(self, s: Settings, src: SourceConfig) -> None:
        from curl_cffi import requests  # lazy: alt fetchers/tests don't need it
        from curl_cffi.requests import exceptions as ex

        self._requests = requests
        self._net_errors = tuple(getattr(ex, n) for n in ("RequestException", "CurlError") if hasattr(ex, n))
        self.cache_dir = s.cache_dir / src.id
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.headers = dict(src.headers)
        self.markers = tuple(m.lower() for m in src.raw.get("block_markers", DEFAULT_MARKERS))
        self.profiles = s.http_impersonate
        self.min_delay = max(0.0, s.http_min_delay)
        self.max_delay = max(self.min_delay, s.http_max_delay)
        self.max_retries, self.backoff, self.timeout = max(0, s.http_max_retries), s.http_backoff_base, s.http_timeout
        self.refresh = s.http_refresh
        self._idx, self._last = 0, 0.0
        self._session = self._new_session()

    @property
    def profile(self) -> str:
        return self.profiles[self._idx % len(self.profiles)]

    def _new_session(self):
        sess = self._requests.Session(impersonate=self.profile)
        sess.headers.update(self.headers)
        return sess

    def _rotate(self) -> None:
        try:
            self._session.close()
        except Exception:
            pass
        self._idx += 1
        self._session = self._new_session()

    def _pace(self) -> None:
        wait = random.uniform(self.min_delay, self.max_delay) - (time.monotonic() - self._last)
        if self._last and wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()

    def _delay(self, attempt: int, resp) -> float:
        ra = resp.headers.get("Retry-After") if resp is not None else None
        try:
            if ra:
                return min(300.0, max(1.0, float(ra)))
        except ValueError:
            pass
        return min(120.0, max(1.0, self.backoff * 2**attempt + random.uniform(0, 1.5)))

    def _challenge(self, html: str) -> bool:
        return len(html) < 15000 and any(m in html[:5000].lower() for m in self.markers)

    def _cache_file(self, url: str) -> Path:
        return self.cache_dir / f"{hashlib.sha256(url.encode()).hexdigest()}.html"

    def discard(self, url: str) -> None:
        self._cache_file(url).unlink(missing_ok=True)

    def fetch(self, url: str) -> str:
        cache = self._cache_file(url)
        if not self.refresh and cache.exists():
            log(f"[cache] {url}")
            return cache.read_text(encoding="utf-8")

        err = "unknown error"
        for attempt in range(self.max_retries + 1):
            self._pace()
            resp, blocked = None, False
            try:
                resp = self._session.get(url, timeout=self.timeout, allow_redirects=True)
                html, status = resp.text, resp.status_code
                if status in (404, 410):
                    raise NotFoundError(f"HTTP {status} for {url}")
                if status == 200 and not self._challenge(html):
                    tmp = cache.with_suffix(".tmp")
                    tmp.write_text(html, encoding="utf-8")
                    os.replace(tmp, cache)
                    return html
                blocked = status in (403, 429, 503, 200)
                err = f"HTTP {status}" + (" (bot challenge)" if self._challenge(html) else "")
            except NotFoundError:
                raise
            except self._net_errors as exc:
                err = f"{type(exc).__name__}: {exc}"
            if attempt >= self.max_retries:
                break
            if blocked:
                self._rotate()
            d = self._delay(attempt, resp)
            log(f"[retry {attempt + 1}/{self.max_retries}] {err} for {url}; sleeping {d:.1f}s "
                f"(profile {self.profile})", "WARNING")
            time.sleep(d)
        raise FetchError(f"Failed to fetch {url} after {self.max_retries + 1} attempts: {err}")


_css = lambda v: v if isinstance(v, str) else ", ".join(v)
_clean = lambda t: " ".join(t.split())


def _norm_dt(v: str | None) -> str | None:
    if not v:
        return None
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00")).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return v  # keep raw text rather than lose it


class ForumExtractor:
    def __init__(self, src: SourceConfig) -> None:
        self.src, raw = src, src.raw
        self.sel = raw.get("selectors", {})
        if missing := [k for k in ("rows", "topic_link", "post_content") if k not in self.sel]:
            raise ConfigError(f"source {src.id!r}: selectors.{missing[0]} is required")
        self.id_re = re.compile(raw["id_regex"]) if raw.get("id_regex") else None
        self.page_param = raw.get("page_param", "page")
        self.drop_same_host = raw.get("exclude_same_host", True)
        self.drop_hosts = tuple(h.lower() for h in raw.get("exclude_hosts", ()))

    def page_url(self, page: int) -> str:
        url = self.src.listing_url
        return url if page <= 1 else f"{url}{'&' if '?' in url else '?'}{self.page_param}={page}"

    def _category(self, soup: BeautifulSoup) -> str | None:
        for css in self.sel.get("category", []):
            if (el := soup.select_one(css)) and (t := _clean(el.get_text(" ", strip=True))):
                return t
        canon, rx = soup.select_one("link[rel='canonical']"), self.sel.get("category_canonical_regex")
        if rx and canon and canon.get("href") and (m := re.search(rx, canon["href"])):
            return m.group(1)
        return None

    def _item_id(self, url: str) -> str:
        m = self.id_re.search(url) if self.id_re else None
        return m.group(1) if m else hashlib.sha1(url.encode()).hexdigest()[:16]  # never drop silently

    def parse_listing(self, html: str, base: str) -> list[Item]:
        soup, sel = BeautifulSoup(html, "html.parser"), self.sel
        category = self._category(soup)
        rows = soup.select(_css(sel["rows"])) or (
            soup.select(_css(sel["rows_fallback"])) if sel.get("rows_fallback") else [])
        items, seen = [], set()
        for row in rows:
            links = row.select(_css(sel["topic_link"]))  # visible text wins over a title tooltip
            a = next((x for x in links if x.get_text(" ", strip=True)),
                     next((x for x in links if x.get("title")), None))
            if a is None or not a.get("href"):
                continue
            url = urljoin(base, a["href"])
            if url in seen:
                continue
            seen.add(url)
            author = next((t for el in row.select(_css(sel["author"])) if not el.select_one("time")
                           and (t := _clean(el.get_text(" ", strip=True)))), None) if sel.get("author") else None
            t_el = row.select_one(sel["time"]) if sel.get("time") else None
            posted = (t_el.get("datetime") or _clean(t_el.get_text(" ", strip=True)) or None) if t_el else None
            items.append(Item(self.src.id, self._item_id(url), _clean(a.get_text(" ", strip=True) or a.get("title", "")), url,
                              author, category, _norm_dt(posted)))
        return items

    def parse_links(self, html: str, base: str) -> list[str]:
        soup, pc = BeautifulSoup(html, "html.parser"), self.sel["post_content"]
        box = next((b for css in ([pc] if isinstance(pc, str) else pc) if (b := soup.select_one(css))), None)
        if box is None:  # login wall, block page or layout change: not the same as "no links"
            raise FetchError(f"post content not found at {base} (login/block page, or selectors out of date)")
        own, out, seen = urlparse(base).netloc.lower(), [], set()
        for a in box.select("a[href]"):
            full = urljoin(base, a["href"].strip())
            p = urlparse(full)
            host = p.netloc.lower()
            if (p.scheme not in ("http", "https") or full in seen or (self.drop_same_host and host == own)
                    or any(x in host for x in self.drop_hosts)):
                continue
            seen.add(full)
            out.append(full)
        return out
