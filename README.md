# Goblin

Three packages that each run on their own, and run together as one app (the monolith).

    uv sync                         # Python 3.14; uv installs it if missing
    uv run playwright install chromium

    uv run goblin                   # monolith: Player + Automation + Watchdog + Jobs + Settings
    uv run player                   # just the player
    uv run automation               # just the automation page
    uv run watcher                  # just the folder watcher
    uv run automation web           # dashboard at http://127.0.0.1:8765
    uv run automation run           # CLI: scrape -> links -> download (automation --help)

`uv run goblin web` and `uv run goblin <command>` still work: the monolith hands them to `automation`.
`uv run --package player python -m player` works too, in a venv that only has that package's dependencies.

## Layout

    pyproject.toml            workspace root; installs every package and the `goblin` command
    config/                   site and host rules for automation; private ones go in config/local/
    data/
      logs/                   goblin.log + console.log (monolith), <package>.log + <package>-console.log (standalone), pipeline.log, failures/
      outputs/automation/     goblin.db, downloads/, cache/
      outputs/player/         default folder offered by Save As / Move
    monolith/                 the combined app
      main.py                 entry point (`goblin`)
      loader.py               finds installed packages through the `goblin.plugins` entry point
      scheduler.py            starts jobs on a timer (GOBLIN_SCHEDULE)
      views/                  layout (navigation + pages), home, jobs, settings
    packages/
      shared/                 paths, .env settings, logging, the Plugin/Job contract, job runner, standalone window
      player/                 plugin.py, ui.py (page), settings.py, archive.py, thumbs.py
      automation/             plugin.py, ui.py (page), settings.py, jobs.py, core/ (engine), web/ (dashboard)
      watcher/                plugin.py, ui.py (page), settings.py

Dependencies point one way: `monolith` uses the packages, the packages use `shared`, and no package imports another.
`shared` never imports Qt at import time, so spawned worker processes stay light.

## How a package plugs in

A package exposes one `shared.plugin.Plugin` (label, icon, order, a page factory, an optional settings-tab factory
and optional jobs) and registers it in its `pyproject.toml`:

    [project.entry-points."goblin.plugins"]
    player = "player.plugin:plugin"

The monolith lists whatever is installed. To add a package, create `packages/<name>`, add it to the root
`dependencies` and `[tool.uv.sources]`, and run `uv sync`. To leave one out, remove it from the root
`dependencies`, or set `GOBLIN_PLUGINS=player,automation` in `.env`. A package that fails to load is logged and
listed on the Home page; the rest still start.

## Jobs

Background work (Automation's *Fetch Data* and *Download Files*) is a `Job`. Each job runs in a thread, one run
per job at a time, and every run shows in **Jobs** (state, progress, elapsed, message) with Stop.
To start jobs on a timer, set `GOBLIN_SCHEDULE=automation.fetch=60,automation.download=180` (minutes) in `.env`.

## Settings and data

Everything is stored in the root `.env` (see `.env.example`); the UI writes changes back to it.
The terminal stays quiet: Qt and FFmpeg messages go to `data/logs/console.log`, the app's own to `goblin.log`.
A package run on its own writes `<package>.log` instead, so several can run side by side (e.g. `player` and `automation` in two terminals).

## Moving from the single-package version

1. Your `.env` keeps working. Extension points written as `goblin.pipeline.*` are mapped to `automation.core.*`.
2. Default folders moved under `data/`. A `.env` copied from the old example pins the old locations
   (`GOBLIN_DB_PATH`, `GOBLIN_DOWNLOAD_DIR`, `GOBLIN_CACHE_DIR`, `GOBLIN_LOG_DIR`), so nothing moves until you
   change them. If you delete those lines, move `data/goblin.db`, `downloads/`, `.cache/` and `logs/` to
   `data/outputs/automation/` (`goblin.db`, `downloads/`, `cache/`) and `data/logs/` first, or the app starts with an empty database.
3. The Watchdog page now comes before Settings, and there is a new Jobs page.

## Tests

    uv run python -m unittest discover -s packages/automation/tests
    uv run python -m unittest discover -s packages/shared/tests
    uv run python -m unittest discover -s tests          # monolith: loader, scheduler, window

The tests run headless (Qt offscreen) with fake fetchers and downloaders.
Not verified: real browser fetching and downloading, media playback and Bluetooth audio, folder watching,
the dashboard in a browser, and Windows.

Use it only for sites and content you are permitted to access. More on the dashboard and configuration:
[docs/dashboard.md](docs/dashboard.md).
