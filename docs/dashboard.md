# Goblin UI

First time only (installs the browser Playwright uses for downloads):

    uv sync
    uv run playwright install chromium

Every time:

    uv run automation web            # opens http://127.0.0.1:8765
    uv run automation web --port 9000 --no-browser

The CLI still works (`uv run automation stats`, `uv run automation run` ...). Don't run a CLI download
and a UI job at the same time: they share one database and would fight over the same links.

## Settings live in `.env` (only there)
Every setting and path is stored in `.env` and nowhere else - not in the browser, not in the database.
Whatever you change on the page (sources ticked, items per source, max links, workers, show browser, ignore cache,
skip option, local folders) is saved to `.env` a moment after you change it; the note at the top of the options card
shows when. Comments and other keys in the file are left alone, and a missing `.env` is created from `.env.example`.
Each job re-reads `.env` when it starts, so hand edits apply to the next job too (restart the UI after changing
`GOBLIN_DB_PATH`, `GOBLIN_DOWNLOAD_DIR` or `GOBLIN_LOG_DIR`). The file wins over variables set in your shell.

| On the page | `.env` key |
|---|---|
| source tick boxes | `GOBLIN_SELECTED_SOURCES` |
| items per source | `GOBLIN_SOURCE_ITEMS` (`src=50,other=new:20`) |
| Max links | `GOBLIN_MAX_LINKS` |
| Download workers / Fetch workers | `GOBLIN_DL_WORKERS` / `GOBLIN_LINKS_WORKERS` |
| Show browser | `GOBLIN_DL_HEADLESS` (inverted) |
| Ignore cache | `GOBLIN_HTTP_REFRESH` |
| Skip items I already have / folders | `GOBLIN_SKIP_LOCAL` / `GOBLIN_LOCAL_DIRS` |

`config/sources.json` and `config/hosts.json` only describe the sites (URLs, selectors, host click recipes); the
paths to those two files are `GOBLIN_SOURCES_FILE` / `GOBLIN_HOSTS_FILE` in `.env`.

## What you see
* **Current job** - which step is running, progress bar (items / links / files), live last log line.
* **Downloading now** - files being downloaded right this second (with a timer), plus how many are queued.
* **Overview** - counts of items and links by status; click a number to filter the tables below.
* **Items / Links / Log** tabs - search, filter, per-item *Download*, per-link *Retry*.

## Items per source
You choose how many **items** to take from each site - never pages. Each source has its own **items** box
(listings are newest first):

| you type | what you get |
|---|---|
| *(blank)* | the default, `GOBLIN_DEFAULT_ITEMS` (25) |
| `50` | the first 50 items |
| `51-100` | items 51 to 100 (skips the newest 50) |
| `new:50` | 50 items you do **not** have in the database yet - walks past known ones automatically |

CLI: `uv run automation scrape --items 20 --source-items source_b=new:50`
(`--items` is the default for every source, `--source-items SRC=SPEC` overrides one; repeatable).

How it works: the listing is read page by page behind the scenes until your count is reached. For `51-100` the
first page tells Goblin how many items a page holds, so it jumps straight to the right page instead of fetching
every page before it. `GOBLIN_MAX_SCAN_PAGES` (default 50) caps how many listing pages one source may walk per
run, so `new:500` on a site where everything is already known cannot crawl forever - it stops and logs a warning.
The boxes are saved to `.env`.

## Files you already downloaded yourself
Tick **Skip items I already have** and list the folders where those files live (one per line, sub-folders are
included). Goblin reads the item id from each file name - the same `ID - name.zip` pattern it uses for its own
downloads - and then, for every item that has a matching file:

* its page is not fetched (**Collect links** skips it), and
* its files are not downloaded (**Download** skips it).

Notes:
* **Files on disk get the status `on_disk`.** Every scan (the **Scan now** button, and every job while the box is
  ticked) sets the status of each item that has a matching file to `on_disk` in the database; an item whose file
  disappears goes back to `links_fetched` (or `new`). Items scraped after a scan are marked right away. Items already
  `downloaded` by Goblin keep that status.
* **Unticked = on_disk items are handled like new ones** (page fetched, files downloaded). The status itself stays
  in the database until the next scan changes it.
* **Scan now** indexes the folders, marks the items and shows what was found: how many files, how many match items in your database,
  and what was ignored (misnamed files, `.part` / `.crdownload` unfinished downloads, empty files, missing folders).
  If *matches* is 0 right after a scrape, the naming or the folder is wrong.
* The index is stored in the database (table `local_files`) and rebuilt on every scan and every job.
* Items on disk show the **on disk** status, and the Items filter and the overview have an *On disk* choice.
* Clicking **Download** on one item, or **Retry** on one link, always goes ahead - it is an explicit request.
* Prefix a folder with a source id to limit it to that source: `source_a=D:\archive`. Useful if two websites could
  ever use the same item id.
* Matching is by id only: if an item has several files and you only saved one of them, the item still counts as done.

Settings: `GOBLIN_SKIP_LOCAL=true` and `GOBLIN_LOCAL_DIRS=D:\a,D:\b` in `.env` (the page edits these for you; a folder path cannot contain a comma).
CLI: `uv run automation download --skip-local --local-dir D:\a --local-dir D:\b` (`--local-dir` implies `--skip-local`;
also on `links` and `run`), and `uv run automation local-scan --local-dir D:\a` to just check what would match.

## Buttons
* **Run everything** = Scrape -> Collect links -> Download.
* **Stop** - lets downloads already in progress finish, returns the queued ones to *pending*.
* **Retry all failed** - failed links back to pending with a fresh attempt budget.
* **Fetch workers** - pages fetched in parallel while collecting links (default 1). Each worker waits its own
  3-8s between requests, so N workers ~ N times the request rate on the forum. Start with 2.
* **Download workers** - parallel browsers for file downloads.
* **Show browser** - run the Playwright browser visibly (useful when a host changes its page).

## Adding a site (JSON only, no code)
Sites live in `config/sources.json`. Shared settings go in a **profile**; a site is then just a name and a URL:

    {
      "profiles": {
        "forum": { "extractor": "forum", "selectors": { ... }, "id_regex": "...", "block_markers": [ ... ] }
      },
      "sources": {
        "source_a":   { "profile": "forum", "listing_url": "https://example.com/forum/1-category-a/" },
        "source_b": { "profile": "forum", "listing_url": "https://example.com/forum/2-category-b/",
                            "selectors": { "author": [".other-author-class"] } }
      }
    }

* A source only writes what is different from its profile (objects are merged, lists/values replaced).
  Profiles can build on other profiles (`"profile": "..."` inside a profile).
* `Referer` is derived from `listing_url` unless you set it. `enabled: false` hides a source from runs.
* The source **id is the database key** - renaming one makes its items look new, so pick ids once.
* A different forum engine = a different profile (new selectors); the code does not change.
* `hosts.json` works the same way (`profiles` + `hosts`), e.g. several hosts sharing one click recipe.

### Keeping your sites in your own file(s)
Point `.env` at any file or folder: `GOBLIN_SOURCES_FILE=my_sites.json` / `GOBLIN_HOSTS_FILE=my_hosts.json`.
* A **folder** loads every `*.json` inside it (profiles can sit in one file, sites in others).
* A file can pull in more with `"include": ["sites/*.json"]` (paths relative to that file).
* The same source / host / profile name twice is an error, not a silent override.

Check what got loaded (and catch typos in selectors) with: `uv run automation check`

## Item statuses
`new` -> `links_fetched` -> `downloaded` (all downloadable links are done). `on_disk` = a matching file already exists
in one of your local folders (see above).

## Host priority (preferred host first, others as fallback)
Give each host a `"priority"` in `config/hosts.json` (lower number = preferred, default 100):

    "host_a": { ..., "priority": 1 },
    "host_b": { ..., "priority": 2 }

Per item, only links of the best-priority host that the item actually has are downloaded. Links of
worse-ranked hosts wait as **standby** and are ignored when deciding whether an item is `downloaded`.
If an item has no host_a link, its host_b link is used. Priorities are re-applied at the start of
every download and after link collection, so changing the numbers takes effect on the next job.
