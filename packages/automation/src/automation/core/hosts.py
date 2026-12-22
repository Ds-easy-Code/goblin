"""File-host downloaders. Contract: __init__(settings, host); download(job) -> Path.
Instances are shared across threads => keep them stateless.

PlaywrightClicksDownloader: click choreography is data (hosts.json 'steps').
  locator: {"test_id"|"text"|"css": ..} or {"role": .., "name": ..}
  actions: wait_visible, wait_enabled, click, sleep, click_until, download (last step)
"""

import os
import re
from pathlib import Path
from urllib.parse import unquote, urlparse
from uuid import uuid4

from automation.core.safety import follow, guard, require_public
from automation.core.base import ConfigError, DownloadError, DownloadJob, HostConfig, Settings, log

_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_CD = re.compile(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", re.I)


def safe_filename(name: str, force_suffix: str | None = None, max_len: int = 180) -> str:
    """Remote names are untrusted: drop dirs/control chars, collapse repeated suffixes."""
    name = Path(name.replace("\\", "/")).name.strip(" .")
    if force_suffix:
        while name.lower().endswith(force_suffix.lower()):
            name = name[: -len(force_suffix)]
        name = (name or "download") + force_suffix
    name = _BAD.sub("_", name) or "download"
    if len(name) > max_len:
        ext = Path(name).suffix[:16]
        name = name[: max_len - len(ext)] + ext
    return name


ALLOWED_SUFFIXES = (".zip", ".rar", ".7z", ".001", ".jpg", ".jpeg", ".png", ".gif", ".webp",
                    ".mp4", ".m4v", ".mkv", ".webm", ".mov", ".avi")


def target_path(job: DownloadJob, remote_name: str, cfg: dict) -> Path:
    """Apply filename rules; never clobber another link's file."""
    name = safe_filename(remote_name, cfg.get("force_suffix"))
    final = job.out_dir / safe_filename(cfg.get("template", "{prefix} - {name}").format(
        prefix=job.prefix, name=name, link_id=job.link_id))
    if final.suffix.lower() not in cfg.get("allowed_suffixes", ALLOWED_SUFFIXES):
        raise DownloadError(f"blocked file type {final.suffix or '(none)'}: {final.name}")
    return final.with_name(f"{final.stem} [{job.link_id}]{final.suffix}") if final.exists() else final


def temp_path(final: Path) -> Path:
    """Hidden, unique .part file: two downloads never write to the same one."""
    return final.with_name(f".{uuid4().hex}.part")


def publish(tmp: Path, final: Path, link_id: int) -> Path:
    """Move a finished file into place without ever replacing an existing one."""
    candidate, n = final, 0
    while True:
        try:
            os.close(os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY))  # claims the name
            break
        except FileExistsError:
            n += 1
            candidate = final.with_name(f"{final.stem} [{link_id}{f'-{n}' if n > 1 else ''}]{final.suffix}")
    try:
        os.replace(tmp, candidate)
    except OSError:
        candidate.unlink(missing_ok=True)
        raise
    return candidate


def _locate(page, spec: dict):
    if "test_id" in spec: return page.get_by_test_id(spec["test_id"])
    if "role" in spec: return page.get_by_role(spec["role"], name=spec.get("name"))
    if "text" in spec: return page.get_by_text(spec["text"])
    if "css" in spec: return page.locator(spec["css"])
    raise ConfigError(f"Unknown locator spec: {spec}")


class PlaywrightClicksDownloader:
    def __init__(self, s: Settings, host: HostConfig) -> None:
        self.s, self.host, o = s, host, host.options
        self.steps = o.get("steps") or []
        if not self.steps or self.steps[-1].get("action") != "download":
            raise ConfigError(f"host {host.key!r}: 'steps' must end with a 'download' step")
        self.nav_timeout, self.close_popups = o.get("nav_timeout_ms", 60_000), o.get("close_popups", True)
        self.name_cfg = o.get("filename", {})
        self._act = {"wait_visible": self._wait_visible, "wait_enabled": self._wait_enabled, "click": self._click,
                     "sleep": self._sleep, "click_until": self._click_until, "download": self._download}
        if bad := [st.get("action") for st in self.steps if st.get("action") not in self._act]:
            raise ConfigError(f"host {host.key!r}: unknown action {bad[0]!r}")

    def _wait_visible(self, page, st, label):
        _locate(page, st["target"]).wait_for(state="visible", timeout=st.get("timeout_ms", 30_000))

    def _wait_enabled(self, page, st, label):
        from playwright.sync_api import expect
        expect(_locate(page, st["target"])).to_be_enabled(timeout=st.get("timeout_ms", 30_000))

    def _click(self, page, st, label):
        _locate(page, st["target"]).click()

    def _sleep(self, page, st, label):
        page.wait_for_timeout(st.get("ms", 1000))

    def _click_until(self, page, st, label):
        from playwright.sync_api import Error as PwError
        click, until = _locate(page, st["click"]), _locate(page, st["until"])
        for n in range(1, st.get("max_clicks", 20) + 1):
            if until.is_visible():
                return
            if click.is_visible():
                try:
                    click.click()
                    page.bring_to_front()
                except PwError as exc:  # an ad overlay stole the click
                    log(f"[{label}] click {n} failed: {type(exc).__name__}", "WARNING")
            page.wait_for_timeout(st.get("pause_ms", 800))
        until.wait_for(state="visible", timeout=st.get("final_timeout_ms", 15_000))

    def _download(self, page, st, label):
        from playwright.sync_api import Error as PwError
        target, tries = _locate(page, st["target"]), st.get("max_tries", 5)
        for n in range(1, tries + 1):
            try:
                with page.expect_download(timeout=st.get("try_timeout_ms", 5_000)) as info:
                    target.click()
                return info.value
            except PwError:
                log(f"[{label}] click {n}/{tries} hit an ad/popup; retrying", "WARNING")
                page.bring_to_front()
        raise DownloadError(f"download did not start after {tries} clicks")

    def download(self, job: DownloadJob) -> Path:
        from playwright.sync_api import Error as PwError, sync_playwright
        label = f"{job.source}:{job.item_id}"
        job.out_dir.mkdir(parents=True, exist_ok=True)
        log(f"[{label}] starting {job.url}")

        def close(popup):
            log(f"[{label}] closing popup {popup.url or '(blank)'}")
            try:
                popup.close()
            except PwError:
                pass

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=self.s.dl_headless)
            ctx = browser.new_context(accept_downloads=True)
            try:
                guard(ctx)
                page = ctx.new_page()
                if self.close_popups:
                    ctx.on("page", close)
                page.goto(require_public(job.url), wait_until="domcontentloaded", timeout=self.nav_timeout)
                dl = None
                for st in self.steps:
                    res = self._act[st["action"]](page, st, label)
                    dl = res if st["action"] == "download" else dl
                require_public(dl.url)
                final = target_path(job, dl.suggested_filename, self.name_cfg)
                tmp = temp_path(final)
                try:
                    dl.save_as(tmp)
                    final = publish(tmp, final, job.link_id)
                finally:
                    tmp.unlink(missing_ok=True)
                log(f"[{label}] saved {final}")
                return final
            finally:
                ctx.close()
                browser.close()


class DirectHttpDownloader:
    """For hosts that serve the file at the link itself."""

    def __init__(self, s: Settings, host: HostConfig) -> None:
        self.s, self.host = s, host

    def download(self, job: DownloadJob) -> Path:
        from curl_cffi import requests
        o = self.host.options
        job.out_dir.mkdir(parents=True, exist_ok=True)
        with requests.Session(impersonate=o.get("impersonate", self.s.http_impersonate[0])) as sess:
            r = follow(lambda u: sess.get(u, stream=True, allow_redirects=False, timeout=o.get("timeout", 60),
                                          headers=o.get("headers") or None), job.url, lambda x: x.status_code)
            try:
                if r.status_code != 200:
                    raise DownloadError(f"HTTP {r.status_code}")
                cd = _CD.search(r.headers.get("Content-Disposition", ""))
                name = unquote(cd.group(1)) if cd else Path(unquote(urlparse(job.url).path)).name
                final = target_path(job, name or "download", o.get("filename", {}))
                tmp = temp_path(final)
                try:
                    with open(tmp, "wb") as fh:
                        for chunk in r.iter_content(65536):
                            fh.write(chunk)
                    return publish(tmp, final, job.link_id)
                finally:
                    tmp.unlink(missing_ok=True)
            finally:
                r.close()
