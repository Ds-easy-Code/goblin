# Automation — implementation state

Working agreement: build **one step at a time**, driven by the user. Update this file
whenever a step is added, started, or finished so nothing is lost between sessions.

## Decisions so far

- All automation data (tasks, scripts, run history) lives **inside this folder**
  (`src/goblin/pages/automation/`).
- Automation data is stored in SQLite (`data/automation.db`) via stdlib `sqlite3`
  (`db.py`); no JSON files. Only the `topics` table exists, keyed by `(site, topic_id)`,
  with `site` (`<adapter>:<host>`), `category` (slug from the forum URL hit, e.g.
  `3-desi-new-pics-hd-sd`), `url`, `title`, fetch `status`, `download_links`
  (newline-separated URLs extracted from the first post of each topic), `created_at`
  (UTC ISO `YYYY-MM-DDTHH:MM:SSZ`, scraped from the first post's start time), plus
  `attempt_count`, `last_attempt_at`, `last_error`. Schema version tracked with
  `PRAGMA user_version` (currently 1).
- Execution model: Playwright sync API in a `QThread` worker (`runner.py`), triggered by
  one Fetch Data button; a threading event lets app shutdown abort mid-run cleanly.
- UI scope: built incrementally, one step at a time.
- **Multi-site design:** every website has its own DOM and URL conventions, so scraping
  lives in per-site adapters (`automation/sites/`). Runner, DB and UI only handle
  normalized records (`ListingRow` / `TopicDetails`); adding a site means adding an
  adapter, not editing the runner.
- Topic identity is `(site, topic_id)` where `site` is `<adapter id>:<hostname>`, so
  equal numeric topic ids on different forums never collide.
- Site start times are stored as UTC ISO (`YYYY-MM-DDTHH:MM:SSZ`); display converts if
  needed. Status columns track fetch state (`new`/`partial`/`fetched`/`failed`),
  attempts and last error so permanently broken topics stop being retried.

## Step list

- [x] Step 1 — Fetch the forum listing URL and extract the topic data.
  - Source: `https://mmsbee69.com/forum/3-desi-new-pics-hd-sd/?sortby=start_date&sortdirection=desc`
  - Result saved to `data/automation.db` (table `topics`, 20 rows with `id`, `category`,
    `url`, `title`, `status`, `download_links`; category derived from forum URL).
- [x] Step 2 — Add Start/Stop buttons to the automation page.
  - Start launches headless Chromium via Playwright in a background thread and opens the
    forum listing URL; Stop closes the browser. Buttons toggle enabled state
    and status messages go to the status line.
- [x] Step 3 — Store automation data in SQLite instead of JSON.
  - Added `db.py` with a single `topics` table (`id`, `category`, `url`, `title`,
    `status`, `download_links`) in `data/automation.db`; migrated 20 topics and removed
    other tables/json. Added `category_from_url()` for `<category>` from
    `/forum/<category>/...`; existing rows set to `3-desi-new-pics-hd-sd`;
    `download_links` filled from topic pages (links come from the first post).
- [x] Step 4 — Populate `download_links` via automation.
  - Start fetches each topic with empty `download_links`, opens its URL in headless
    Chromium, extracts all `http(s)` anchors from the first post (`article.cPost` →
    `[data-role='commentContent'] a[href]`), dedupes, and saves newline-separated links.
    Failed/no-link topics are skipped and retried on the next run; Stop aborts between
    topics. All 20 existing topics were populated.
- [x] Step 5 — Add `created_at` to `topics`.
  - New column `created_at` (`TEXT`, local `YYYY-MM-DD HH:MM:SS`) holds the date/time the
    topic was started/posted **on the website**, not when the row was inserted. It is
    scraped from the first post's `<time datetime>` (`article.cPost`), converted to local
    time. `init_db()` adds the column to older databases; rows with an empty value are
    re-visited by the next Start and filled in (`pending_topics()` selects topics missing
    links or a start date). All 20 existing topics were backfilled from the live pages.
- [x] Step 6 — Discover new topics from the listing + single Fetch Data button.
  - Each run opens every forum listing in `FORUM_URLS` (initially the one category URL,
    sorted by start date desc; page 1 is the only page that actually paginates —
    `/page/2/` repeats page 1), reads every row (initially from the wrong sidebar
    `table.ipsTable` widget — see Step 8; topic link title + `time[datetime]`),
    derives the topic id from `/topic/<id>`, and inserts unseen topics via `add_topic()`
    (`INSERT OR IGNORE`) with `created_at` from the listing time. Rows already tracked
    are untouched. New topics have empty `download_links`, so the same run then fetches
    their links/start date from the topic page. The Start/Stop buttons were replaced by
    one **Fetch Data** button (disabled while the worker runs). The 3 newest topics
    (152640, 152687, 152710) plus pinned 78601 were found and populated (24 rows total).
- [x] Step 7 — Support multiple listing URLs.
  - `FORUM_URLS` now holds both `3-desi-new-pics-hd-sd` and `2-desi-new-videos-hd-sd`
    (same start-date-desc sort). Each run scans all of them; category comes from the
    listing URL that found the topic, and duplicates are ignored.
- [x] Step 8 — Fix listing scraper: read the real topic list, not the sidebar widget.
  - The earlier selector (`table.ipsTable tbody > tr`) hit a sidebar "latest topics"
    widget (5 rows, same topics on every forum page), while the real listing on **both**
    forums is a 20-item gallery in the main area: `#ipsLayout_mainArea
    ol.cTopicList .tthumb_gal_item`. That's why new video topics were invisible.
  - `_sync_listing()` now reads `.tthumb_gal_item` → `.tthumb_gal_title a[href*="/topic/"]`
    for URL/title and `time[datetime]` for start date (falls back to the thumbnail link's
    title if needed). The real listing is authoritative: existing rows get corrected
    category via `set_category()` and missing titles filled via `set_title()`.
  - Ran against both forums: 19 new video topics added and populated (152653–152709),
    all missing titles backfilled; DB now 43 rows (23 pics + 20 videos), nothing empty.
- [x] Step 9 — Move listing URLs out of code into Settings.
  - Removed the hardcoded `FORUM_URLS` constant. URLs now come from `.env` key
    `AUTOMATION_FORUM_URLS` (JSON array) read at the start of each run; if empty, status
    says to add them in Settings → Automation.
  - Added `settings/automation_settings.py` (`AutomationTab`): URL input with Add/Remove
    (validates `http(s)://`, saves immediately, dedupes). Registered as the "Automation"
    tab. `.env` seeded with both forum URLs. (Later reworked in Step 10.)
- [x] Step 10 — Per-URL topic count + pagination.
  - Each URL entry now has a "Topics to fetch" number (default 20, editable via a spin box
    beside the URL in Settings → Automation). Storage: JSON array of
    `{"url": str, "limit": int}` handled by new `automation/urls.py`
    (`load_entries`/`save_entries`, also reads old plain-URL lists with default 20);
    `config.get_list/set_list` were replaced by generic `config.get_json/set_json`.
  - `runner.py` scans up to `limit` newest topics per listing: page 1 first, then
    appends `&page=N` (site redirects to `/page/N/`) while fewer than `limit` topics have
    been seen; stops when a page yields no new rows. All scanned topics are inserted/
    updated (category/title) in DB; new ones then get links/start date fetched.
  - Verified with limit 25 on videos forum: page 2 scanned, 4 new topics added and
    populated; test rows then removed and limit restored to 20 (43 rows, idempotent).
- [x] Step 11 — Detailed automation logging for diagnosing missing details.
  - `runner.py` now logs (logger `goblin.automation`): run start/end with elapsed time
    and configured entries, every page navigation (final URL, HTTP status, duration),
    listing page row counts and each row's topic id/title/start date, per-topic `id`,
    links found, `created_at`, and duration. `db.py` logs each link/date save.
  - When a topic page yields no links or no start date, the warning includes the
    rendered page state (`final_url`, `title`, `posts`, first-post content present,
    anchor count) so login walls/anti-bot pages are obvious instead of silent.
  - After every run the remaining topic ids are logged as a warning, and the final
    status message includes the pending count. Settings → Logging level **DEBUG**
    turns this on; Playwright/asyncio DEBUG output is held at INFO so app lines stay
    readable. Verified on the 7 topics that were missing links (152532–152565): all
    fetched and saved, DB now has no pending topics.

## Architecture review steps (all completed)

- [x] Step 12 — Phase 0: correctness hardening.
  - Per-topic extraction is wrapped in try/except, so a broken page is recorded as
    failed and the rest of the batch continues.
  - `_goto()` retries once on exceptions and retryable HTTP statuses (429/5xx) with
    stop-aware backoff; entries have a request delay (`delay_ms`) applied between
    listing pages, listings and topics.
  - Persistent fetch state: composite primary key `(site, topic_id)`, new columns
    `status` (`new`/`partial`/`fetched`/`failed`), `attempt_count`, `last_attempt_at`,
    `last_error`. `record_fetch()` updates them atomically and classifies the result.
    `pending_topics()` stops retrying a row after `MAX_ATTEMPTS = 3`.
  - Versioned migrations via `PRAGMA user_version` (currently 1); legacy `id`-based
    table rebuilt in place, `site` backfilled as `ips:<host>`, start times converted
    from local wall-clock to UTC ISO (`YYYY-MM-DDTHH:MM:SSZ`).
  - Verified: migration on a copy + real DB preserved all 72 rows; bogus topic 404
    recorded as `failed` with error, `attempt_count=1`; finite pending drain checked.
- [x] Step 13 — Phase 1: site adapter seam.
  - Added `automation/sites/`: `base.py` (`ListingRow`, `TopicDetails`, `SiteAdapter`
    protocol, `host_of`/`default_site_key`), `ips.py` (`IpsAdapter` with all IPS
    selectors, pagination, topic-id/category parsing, link extraction, first-post-only
    start date, page diagnostics), `__init__.py` (registry, explicit-id lookup,
    URL auto-detection, `resolve_adapter`).
  - `runner.py` no longer contains selectors or URL-shape assumptions; it talks to
    adapters only. `db.py` no longer parses categories/URLs.
  - `timeutil.py` holds shared UTC conversion (`to_utc_timestamp`, `utc_now`).
- [x] Step 14 — Phase 2: multi-site config & UI.
  - `urls.py` now uses `ForumEntry(url, limit, adapter, timeout_ms, delay_ms)`
    (defaults: adapter auto, 30000 ms timeout, 500 ms delay). `load_entries()` still
    accepts old plain-URL and `{url, limit}` entries; `save_entries()` omits defaults.
  - Settings → Automation table shows adapter (Auto-detect + registered adapters),
    topics, delay and timeout per URL; edits save immediately. Add row has matching
    controls. Verified offscreen that the existing two `.env` entries load into the
    5-column table with Auto-detect selected.
  - Runner logs per-run entry options, per-site summary counts, and reports entry
    resolution/load errors on the status line without aborting the run.
- [x] Step 15 — Phase 3: operability.
  - Failing/empty topic pages are saved (first 500 KB) to
    `logs/automation-failures/<site>_<topic_id>.html` for offline selector debugging.
  - Per-site summary logged (`Site <site>: N new, M updated, K failed`); pending rows
    include `<site>:<topic_id>` in warnings.
  - **Adding a new website:** create `automation/sites/<name>.py` implementing
    `SiteAdapter` (id/label/hosts, matches, site_key, category_from_url,
    listing_page_url, wait_ready, extract_listing, extract_topic, page_state), append
    it to `_ADAPTERS` in `sites/__init__.py`, and update the adapter list in Settings
    automatically picks it up. No runner/db/UI edits are needed.
  - Verified end-to-end on a temp DB copy: listing scan, pending topic 152565 fetched
    (11 links, UTC start date), bogus 404 topic failed with diagnostic + recorded
    error, summary/status correct.
- [x] Step 16 — Windows `.env` save resilience.
  - `config.set()` retries the atomic `set_key` replace up to 5 times with short
    backoff on `PermissionError` (another process briefly holding `.env` causes
    `WinError 5` from `os.replace`), then falls back to an in-place line rewrite that
    preserves other keys/comments. Writes are serialized with a lock.
  - Automation settings save slot catches `OSError` after retries and shows a warning
    instead of an unhandled Qt traceback.
  - Verified retry and fallback paths on a temp `.env` copy (keys, comments, quoting,
    JSON round-trip).

- [x] Step 17 — Download `download_links` with per-host downloaders.
  - New `downloads` SQLite table (schema v2) mirrors every topic's newline-separated
    `download_links` into one queue row per `(site, topic_id, url)` with `host`, `status`
    (`new`/`downloaded`/`failed`), `path`, `attempt_count`, `last_attempt_at`,
    `last_error`; `sync_download_links()` keeps stale queued rows in check (downloaded
    history kept) and `pending_downloads()` selects retryable rows grouped by host.
  - New `downloads/` package: `Downloader` protocol + `GenericDownloader` engine
    (direct binary documents, click-through download controls with countdown waits,
    media selectors, largest-image fallback, atomic `.part` saves, sanitized unique
    filenames, 2 GiB cap), per-host classes in `file_hosts.py` (upfiles, torupload,
    myupload, cloudfam, frdl, upbin, streamfiles), `image_hosts.py` (imagetwist,
    imagenimage), `video_hosts.py` (streamtape, vidara, seen, luplaylu), fallback for
    unknown hosts, and `settings.py` for `AUTOMATION_DOWNLOAD_DIR`.
  - `downloader.py` `DownloadRunner(QThread)` runs the queue in headless Chromium
    (`accept_downloads=True`), imports Playwright lazily, paces requests, isolates
    per-link errors, dumps failure HTML, and records results. Shared retrying `goto()`
    and failure-HTML writer moved to `browser.py` and reused by `runner.py`.
  - Automation page now has **Fetch Data** + **Download Files** buttons (mutually
    exclusive while a worker runs); Settings → Automation edits the download folder
    (fallback: `PLAYER_DEFAULT_SAVE_DIR`, then `<repo>/downloads`, gitignored).
  - Verified on a temp DB copy (migration 40 topics preserved, 673 links queued,
    record transitions) and offscreen GUI smoke; live per-host selector runs still need
    manual tuning against the failure snapshots.

## Current file layout

```
automation/
├── __init__.py   # lazy `Page` export
├── app.py        # GUI: Automation page with Fetch Data + Download Files buttons
├── browser.py    # shared Playwright goto/retry + failure-HTML helpers
├── db.py         # SQLite storage (`data/automation.db`): topics + downloads tables
├── downloader.py # QThread: downloads queued links via host downloaders
├── runner.py     # QThread orchestrator: listings + topic fetches via site adapters
├── timeutil.py   # UTC timestamp helpers shared by db and adapters
├── urls.py       # AUTOMATION_FORUM_URLS entries (ForumEntry config dataclass)
├── downloads/
│   ├── __init__.py   # downloader registry + generic fallback resolution
│   ├── base.py       # DownloadOutcome/Downloader protocol + GenericDownloader engine
│   ├── file_hosts.py # file-locker downloaders
│   ├── image_hosts.py# image-host downloaders
│   ├── video_hosts.py# video-host downloaders
│   └── settings.py   # AUTOMATION_DOWNLOAD_DIR load/save + fallback
├── sites/
│   ├── __init__.py   # adapter registry + auto-detection by URL host
│   ├── base.py       # ListingRow/TopicDetails + SiteAdapter protocol
│   └── ips.py        # Invision Community adapter (mmsbee69.com)
├── data/
│   └── automation.db # SQLite database: topics + downloads tables (schema v2)
└── STATE.md      # this file
```
