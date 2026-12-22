"""Core downloader contract plus the generic click/media download engine.

Remote pages are untrusted: filenames are sanitized, sizes are capped, and nothing
is ever executed or extracted. Per-host modules only supply selectors and timings.
"""

import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable
from urllib.parse import unquote, urljoin, urlparse

from pathvalidate import sanitize_filename

from automation.core.safety import follow, require_public


log = logging.getLogger("goblin.automation.downloads")

MAX_DOWNLOAD_BYTES = 2 * 1024**3
_FILENAME_STAR_RE = re.compile(r"filename\*\s*=\s*(?:UTF-8|utf-8)''([^;]+)", re.I)
_FILENAME_RE = re.compile(r'filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;]+)', re.I)
_CONTROL_CSS = "a, button, input[type=submit], [role=button]"

DEFAULT_CLICK_SELECTORS = (
    "a[href*='download' i]",
    "a[download]",
    "button[id*='download' i]",
    "input[type=submit][value*='download' i]",
    "#download",
    "#btn-download",
    "#downloadbtn",
    "#btn_download",
    ".btn-download",
    ".download-button",
)

DEFAULT_MEDIA_SELECTORS = (
    "video[src]",
    "video source[src]",
    "a[href$='.zip' i]",
    "a[href$='.rar' i]",
    "a[href$='.7z' i]",
    "a[href$='.mp4' i]",
    "a[href$='.mkv' i]",
)


@dataclass(eq=False)
class DownloadOutcome:
    ok: bool = False
    path: Path | None = None
    error: str = ""


@runtime_checkable
class Downloader(Protocol):
    """Per-host download contract (one downloader per website family)."""

    id: str
    label: str
    hosts: tuple[str, ...]

    def matches(self, url: str) -> bool: ...

    def download(
        self,
        context,
        page,
        url: str,
        dest_dir: Path,
        timeout_ms: int,
        stop: threading.Event,
    ) -> DownloadOutcome: ...


def host_of(url: str) -> str:
    return (urlparse(url).hostname or "").lower().removeprefix("www.")


def goto(page, url: str, timeout_ms: int, stop: threading.Event) -> tuple[bool, str]:
    error = ""
    for attempt in (1, 2):
        try:
            response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            status = response.status if response else 0
            if status not in (429, 500, 502, 503, 504):
                return True, ""
            error = f"HTTP {status}"
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        if attempt == 1 and stop.wait(1.5):
            break
    return False, error


def safe_name(name: str, fallback: str = "download") -> str:
    """Flatten to a single sanitized filename; never trust remote paths."""
    raw = str(name or "").replace("\\", "/")
    raw = unquote(Path(raw).name).strip()
    cleaned = sanitize_filename(raw, platform="universal").strip().strip(".")
    if not cleaned or cleaned in (".", ".."):
        cleaned = (
            sanitize_filename(str(fallback or "download"), platform="universal")
            or "download"
        )
    return cleaned


def filename_from_disposition(value: str) -> str:
    if not value:
        return ""
    match = _FILENAME_STAR_RE.search(value)
    if match:
        return unquote(match.group(1).strip().strip("\"'"))
    match = _FILENAME_RE.search(value)
    if match:
        return unquote((match.group(1) or match.group(2) or "").strip().strip("\"'"))
    return ""


def unique_path(dest_dir: Path, name: str) -> Path:
    candidate = dest_dir / name
    if not candidate.exists():
        return candidate
    stem, suffix = candidate.stem, candidate.suffix
    for index in range(1, 1000):
        candidate = dest_dir / f"{stem} ({index}){suffix}"
        if not candidate.exists():
            return candidate
    return dest_dir / f"{stem}-{time.time_ns()}{suffix}"


def save_bytes(dest_dir: Path, name: str, data: bytes) -> Path:
    dest = unique_path(dest_dir, safe_name(name))
    tmp = dest.with_name(dest.name + ".part")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, dest)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return dest


def save_download(download, dest_dir: Path) -> Path:
    require_public(download.url)
    name = safe_name(download.suggested_filename or "download")
    dest = unique_path(dest_dir, name)
    tmp = dest.with_name(dest.name + ".part")
    try:
        download.save_as(str(tmp))
        failure = download.failure()
        if failure:
            raise RuntimeError(f"Browser download failed: {failure}")
        size = tmp.stat().st_size
        if size <= 0:
            raise RuntimeError("Browser download produced an empty file")
        if size > MAX_DOWNLOAD_BYTES:
            raise ValueError(
                f"Download too large ({size} bytes; max {MAX_DOWNLOAD_BYTES})"
            )
        os.replace(tmp, dest)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return dest


def save_response(response, dest_dir: Path, fallback_name: str = "") -> Path:
    headers = response.headers or {}
    name = filename_from_disposition(headers.get("content-disposition", ""))
    if not name:
        name = unquote(Path(urlparse(response.url).path).name)
    if not name:
        name = fallback_name
    name = safe_name(name, fallback_name or "download")
    length = str(headers.get("content-length", "")).strip()
    if length.isdigit() and int(length) > MAX_DOWNLOAD_BYTES:
        raise ValueError(
            f"File too large ({int(length)} bytes; max {MAX_DOWNLOAD_BYTES})"
        )
    data = response.body()
    if len(data) > MAX_DOWNLOAD_BYTES:
        raise ValueError(
            f"File too large ({len(data)} bytes; max {MAX_DOWNLOAD_BYTES})"
        )
    return save_bytes(dest_dir, name, data)


def fetch_to_dir(context, url: str, dest_dir: Path, timeout_ms: int) -> Path | None:
    response = follow(lambda u: context.request.get(u, timeout=timeout_ms, max_redirects=0),
                      url, lambda x: x.status)
    try:
        if not response.ok:
            log.debug("Direct fetch %s -> HTTP %s", url, response.status)
            return None
        return save_response(response, dest_dir)
    finally:
        dispose = getattr(response, "dispose", None)
        if callable(dispose):
            dispose()


class GenericDownloader:
    """Click download controls, wait through countdowns, then fall back to media URLs."""

    id = "generic"
    label = "Generic"
    hosts: tuple[str, ...] = ()
    click_selectors: tuple[str, ...] = DEFAULT_CLICK_SELECTORS
    media_selectors: tuple[str, ...] = DEFAULT_MEDIA_SELECTORS
    wait_ms = 1_500
    settle_ms = 2_500
    click_timeout_ms = 10_000
    max_clicks = 3
    largest_image_fallback = False

    def matches(self, url: str) -> bool:
        host = host_of(url)
        return any(
            host == h.lower().removeprefix("www.")
            or host.endswith("." + h.lower().removeprefix("www."))
            for h in self.hosts
        )

    def download(
        self,
        context,
        page,
        url: str,
        dest_dir: Path,
        timeout_ms: int,
        stop: threading.Event,
    ) -> DownloadOutcome:
        dest_dir.mkdir(parents=True, exist_ok=True)
        ok, error = goto(page, url, timeout_ms, stop)
        if not ok:
            return DownloadOutcome(error=error)
        if stop.is_set():
            return DownloadOutcome(error="Stopped")
        self._settle(page, stop, self.wait_ms)
        self._drop_targets(page)
        direct = self._direct_media(context, page, url, dest_dir, timeout_ms)
        if direct is not None:
            return DownloadOutcome(ok=True, path=direct)
        errors: list[str] = []
        for step in range(self.max_clicks):
            if stop.is_set():
                return DownloadOutcome(error="Stopped")
            control = self._find_control(page)
            if control is None:
                break
            try:
                with page.expect_download(timeout=self.click_timeout_ms) as info:
                    control.click(timeout=timeout_ms)
            except Exception as exc:
                errors.append(f"click {step + 1}: {type(exc).__name__}")
                log.debug(
                    "Click %d on %s did not start a download: %s",
                    step + 1,
                    url,
                    exc,
                )
                self._settle(page, stop, self.settle_ms)
                self._drop_targets(page)
                continue
            try:
                path = save_download(info.value, dest_dir)
            except Exception as exc:
                return DownloadOutcome(error=f"Could not save download: {exc}")
            return DownloadOutcome(ok=True, path=path)
        if stop.is_set():
            return DownloadOutcome(error="Stopped")
        try:
            path = self._download_media(context, page, dest_dir, timeout_ms)
        except Exception as exc:
            errors.append(f"media: {type(exc).__name__}: {exc}")
            log.debug("Media fetch failed for %s: %s", url, exc)
            path = None
        if path is not None:
            return DownloadOutcome(ok=True, path=path)
        return DownloadOutcome(
            error="; ".join(errors) or "No download control or media URL found"
        )

    def _settle(self, page, stop: threading.Event, ms: int) -> None:
        if ms > 0 and stop.wait(ms / 1000):
            return
        try:
            page.wait_for_load_state("domcontentloaded", timeout=5_000)
        except Exception:
            pass

    @staticmethod
    def _direct_media(context, page, url: str, dest_dir: Path, timeout_ms: int):
        """Direct media/file URLs render as a binary document instead of HTML."""
        try:
            content_type = page.evaluate("() => document.contentType || ''") or ""
        except Exception:
            return None
        if not isinstance(content_type, str):
            return None
        binary_types = {
            "application/octet-stream",
            "application/zip",
            "application/x-zip-compressed",
            "application/x-rar-compressed",
            "application/x-7z-compressed",
            "application/pdf",
        }
        if not (
            content_type.startswith(("image/", "video/", "audio/"))
            or content_type in binary_types
        ):
            return None
        try:
            return fetch_to_dir(context, page.url or url, dest_dir, timeout_ms)
        except Exception as exc:
            log.debug("Direct media fetch failed for %s: %s", url, exc)
            return None

    @staticmethod
    def _drop_targets(page) -> None:
        try:
            page.evaluate(
                "() => document.querySelectorAll('a[target]')"
                ".forEach(a => a.removeAttribute('target'))"
            )
        except Exception:
            pass

    def _find_control(self, page):
        for selector in self.click_selectors:
            try:
                locator = page.locator(selector).first
                if locator.count() and locator.is_visible():
                    return locator
            except Exception:
                continue
        try:
            index = page.evaluate(
                """() => {
                    const nodes = Array.from(document.querySelectorAll(
                        "a, button, input[type=submit], [role=button]"
                    ));
                    const visible = n => !!(n.offsetWidth || n.offsetHeight
                        || n.getClientRects().length);
                    const haystack = n => ((n.innerText || n.value || '') + ' '
                        + (n.getAttribute('href') || '') + ' '
                        + (n.id || '') + ' ' + (n.className || '') + ' '
                        + (n.getAttribute('title') || '') + ' '
                        + (n.getAttribute('aria-label') || '')).toLowerCase();
                    for (let i = 0; i < nodes.length; i++) {
                        const n = nodes[i];
                        if (!visible(n)) continue;
                        if (n.closest('header, nav, footer')) continue;
                        if (haystack(n).includes('download')) return i;
                    }
                    return -1;
                }"""
            )
        except Exception:
            return None
        if isinstance(index, int) and index >= 0:
            locator = page.locator(_CONTROL_CSS).nth(index)
            try:
                if locator.is_visible():
                    return locator
            except Exception:
                return None
        return None

    def _download_media(self, context, page, dest_dir: Path, timeout_ms: int):
        for selector in self.media_selectors:
            try:
                locator = page.locator(selector).first
                if not locator.count():
                    continue
                raw = locator.get_attribute("src") or locator.get_attribute("href") or ""
            except Exception:
                continue
            if not raw:
                continue
            target = urljoin(page.url, raw)
            if not target.startswith(("http://", "https://")):
                continue
            path = fetch_to_dir(context, target, dest_dir, timeout_ms)
            if path is not None:
                return path
        if self.largest_image_fallback:
            target = self._largest_image(page)
            if target:
                return fetch_to_dir(context, target, dest_dir, timeout_ms)
        return None

    @staticmethod
    def _largest_image(page) -> str:
        try:
            value = page.evaluate(
                """() => {
                    let best = '';
                    let area = 0;
                    for (const img of document.images) {
                        const w = img.naturalWidth || img.width || 0;
                        const h = img.naturalHeight || img.height || 0;
                        if (img.src && img.src.startsWith('http')
                            && w * h > area) {
                            area = w * h;
                            best = img.src;
                        }
                    }
                    return best;
                }"""
            )
        except Exception:
            return ""
        return value if isinstance(value, str) else ""
