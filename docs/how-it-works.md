# How it works

## One run, step by step

```
 read dashboard aliases, delete dashboard updates older than web.keep_days
        │
        ▼
Suwayomi downloads/mangas/<source>/<manga>/*.cbz
        │  whole manga folder untouched for settle_seconds
        │  and no chapters left in Suwayomi's download queue
        ▼
 ComicInfo.xml <Series>  ──►  Suwayomi GraphQL: which manga, which category?
        │
        ▼
 category → library (config)  ──►  Kavita API: does the series exist in that library?
        │
        ▼
 move .cbz files to <library>/<series folder>
        │
        ├─ new series      → POST /api/Library/scan   (once per library)
        └─ existing series → POST /api/Series/scan
        │
        ▼
 wait for new series to appear → ntfy notification (and optional Discord card) → dashboard history
        (Kavita series name; each chapter marked new, replaced or duplicate)
        │
        ▼
 every unlocked Kavita series → Suwayomi cover (original file from Suwayomi's thumbnails folder) → upload + lock
        │
        ▼
 light novels (optional): <input>/<Series>/<file>.epub → Kavita novel library folder → scan
        → own ntfy topic / Discord channel → dashboard history (Novels)
```

At the start of a run the aliases are synced: manga of the official category are added with a Kavita source still to be set,
and manga of `ADULT` / `ADULT_COMPLETE` without an official or uncensored version are added as "No official yet" (still
processed as normal; titles that already have an official version, and hidden ones, are left out).

## Matching

A downloaded folder is matched to a Suwayomi manga by, in order: the exact ComicInfo `<Series>`,
the exact folder name, then a loose comparison of both (case, accents, punctuation and spaces
ignored; Japanese/Korean characters kept). If two Suwayomi entries share a title, the one from the
same source folder wins.

A Suwayomi manga is matched to a Kavita series inside the target library by name, original name or
localized name (exact, then loose), then by folder name, and finally with bracketed decorations
removed (`(Official)`, `[Digital]`, `〘Official〙`, `【Mature】` …). That last step is only accepted when
it points to a single series, so it never guesses between two candidates. An alias is tried first:
one added on the dashboard, else one from `aliases` in `config.yml`.

At the start of every run, manga in the Suwayomi category `suwayomi.official_library` (default `ADULT_OFFICIAL`) get an
alias with an **empty** Kavita source (source type official), unless they already have an alias. The run logs each
one it adds. A manga whose alias has an empty Kavita source is skipped (reported as skipped) and its files stay in
Suwayomi's folder until the Kavita series is filled in on the dashboard.

New chapters are always moved into the folder Kavita already uses for the series, so a series is
never split across two folders.

### Renamed series

Kavita groups chapters by the `<Series>` name in each chapter's `ComicInfo.xml`, and Suwayomi writes
the manga's *current* title there. When a source renames a manga (for example drops "(Official)"),
new chapters would carry a different name than the existing Kavita series and Kavita would create a
second series. With `kavita.align_series_name: true` (default) the service rewrites `<Series>` in
the newly moved chapters to the name Kavita already uses. Only that one field changes; the archive
is rebuilt and swapped in atomically.

## Suwayomi API calls

Two GraphQL queries per run (`POST /api/graphql`, basic auth if configured). The library:

```graphql
query MoveMangaLibrary {
  mangas(condition: {inLibrary: true}) {
    nodes {
      id title thumbnailUrl
      source { id displayName }
      categories { nodes { id name } }
    }
  }
}
```

and the download queue, so a manga that still has chapters `QUEUED` or `DOWNLOADING` waits for the
next run (`ERROR` and `FINISHED` entries are ignored; if the query fails, only the folder timer is
used). Suwayomi downloads a chapter's pages to its cache and writes the `.cbz` into the manga folder
at the end, so a big chapter can leave the folder unchanged for minutes; the queue covers that gap.

```graphql
query MoveMangaDownloadQueue {
  downloadStatus { queue { state manga { id title } } }
}
```

Covers are read from Suwayomi's `thumbnails/<id>.*` files and used as they are (the image type is detected from the
file content): the dashboard, ntfy, Discord and the Kavita cover upload all get the original file. Nothing is converted,
copied or cached. Only when a file is missing is the image asked from `GET /api/v1/manga/<id>/thumbnail`, and that
answer is not stored. (Before 3.6.0 covers were converted to PNG in `data/thumbnails/` and copied to a thumbnail export
folder; both are gone, and the old `data/thumbnails/` folder can be deleted.)

## Kavita API calls

| Call | Used for |
|---|---|
| `POST /api/Plugin/authenticate?apiKey=…&pluginName=MoveManga` | get a JWT; renewed automatically on HTTP 401 |
| `POST /api/Series/all-v2?PageNumber=1&PageSize=0` | every series with `libraryId`, `folderPath`, `coverImageLocked` (`PageSize=0` = no paging) |
| `POST /api/Library/scan?libraryId=…&force=false` | import new series |
| `POST /api/Series/scan` `{libraryId, seriesId}` | import new chapters of an existing series |
| `POST /api/Upload/upload-by-file` (multipart `file`) | stage a cover image (Kavita ≥ 0.9.1) |
| `POST /api/Upload/series` `{id, fileName, lockCover}` | set the staged image as series cover |
| `POST /api/Upload/series` `{id, url: <base64>, lockCover}` | fallback for Kavita < 0.9.1 |

Scan requests are collected during a run and sent one at a time, `kavita.scan_delay` seconds apart
(10 by default). Before each one Manga Manager waits until Kavita is not scanning: it checks
`GET /api/Server/is-task-running?methodName=…&queue=scan` for `ScanSeries`, `ScanLibrary`,
`ScanLibraries` and `ScanFolder` (needs an admin API key) and, on Kavita versions that have it,
`GET /api/Server/activity`, which also lists delayed scans (a 404 there is ignored). While Kavita
is busy it re-checks every `kavita.scan_poll_interval` seconds (15); an API error counts as "unknown"
and is retried the same way (the wait is logged once, then once a minute). After `kavita.scan_wait_timeout` seconds (1800) it scans anyway. The same
series or library requested twice is scanned once. A library scan replaces the series scans of that
library, because it covers them. Libraries are handled smallest first (by series count).

The Double Chapters tab uses the same busy check and timings for its rescans: bulk apply scans one series
at a time (`kavita.scan_delay` apart), web requests wait at most 30 s.

**Bulk library scans** (`kavita.scan_bulk_enabled`, off by default): when MORE than
`kavita.scan_bulk_threshold` (5) different series were updated in one library during a run, a single
library scan is sent instead of one scan per series. A series counts once however many chapters
it got; exactly the threshold or fewer still get individual scans. Each library is judged separately,
and only libraries with at least one updated series are scanned. If one request fails, the others are
still sent; the next run is scheduled only after the current one ends, so runs never overlap.

Only libraries listed in the config are touched; other Kavita libraries (4, 5, 6 in v1) are ignored.

## Dashboard API

| Endpoint | Returns |
|---|---|
| `GET /api/updates?limit=&offset=&category=&kind=new\|updated&q=` | paged history, newest first |
| `GET /api/status` | totals, last run, scheduler state |
| `POST /api/run` | start a run now (403 when `web.allow_manual_run` is false, 409 when one is running) |
| `GET /api/aliases` | every alias (`source`: `dashboard` or `config`; `overridden` when a dashboard alias replaces a config one) and `can_edit` |
| `POST /api/aliases` | add or change an alias: `{"suwayomi_title", "kavita_name", "previous"?}` (403 for accounts not in `config.yml` when the login is on) |
| `POST /api/aliases/delete` | delete a dashboard alias: `{"suwayomi_title"}` |
| `GET /api/aliases/suggestions` | Suwayomi titles and Kavita series names for the alias form, plus `manga` (`title`, Suwayomi `id` for the cover, `category`) for the cover cards (cached 10 minutes) |
| `GET /frame/<category>/<n>` | the category's n-th frame (`/frame/<category>` is the first) |
| `GET /thumb/<suwayomi id>.png` | cached cover (`?s=<signature>` opens it without a login) |
| `GET/POST /login`, `GET/POST /signup`, `POST /logout` | dashboard login (when `web.auth.enabled`) |
| `GET /health` | container health check (never needs a login) |

Each update in `/api/updates` has `chapters`, `replaced` (a file with the same name was overwritten)
and `duplicates` (Kavita already had that chapter under another file name; both files are kept).
The other chapters are new. Updates from before 2.1.0 have an empty `replaced` list; updates from
before 2.4.0 have an empty `duplicates` list, and back then a duplicate was listed under `replaced`.

With `web.auth.enabled`, every endpoint except `/health`, `/login` and `/signup` returns 401 (API) or
redirects to the login page. POST requests from another site are refused.

All links in the page are relative, so it also works behind a reverse proxy on a sub-path.

## Files in `data/`

| Path | What |
|---|---|
| `history.db` | SQLite: `updates` (dashboard, `web.keep_days` kept), `runs` (last 500 runs), `cover_uploads`, `users` (sign-up accounts), `aliases` (added on the dashboard) |
| `secret_key` | signs logins and cover links (only when `web.auth.secret_key` / `WEB_SECRET_KEY` is empty) |
| `logs/move-manga.log` | log file, rotated at midnight, 14 days kept |

Deleting `data/` is safe: you lose the dashboard history, the aliases added on the dashboard and the
accounts made on the sign-up page, and everyone has to log in again.

## Cover links in notifications

ntfy (phone app) and Discord load covers without a login session, so notifications carry **signed** links:
`<notify.dashboard_url>/thumb/<suwayomi id>.png?s=<sig>` and `/kcover/<kavita series id>.png?s=<sig>` (novels and
fanfiction use the Kavita series cover). `sig` is the first 32 hex characters of HMAC-SHA256 over `cover:<kind>:<id>` with
the installation's stored secret (the one that signs login cookies, kept in the settings table, so links survive restarts).
The signature does not expire (ntfy keeps attachment URLs), is bound to one kind and id, and a request with a missing or
wrong signature and no login gets a plain 404, so ids cannot be enumerated. Set **Settings > Notifications > Dashboard link
in messages** to the public https address (the one your reverse proxy serves); without it, notifications have no cover.

## Doubles refusals

"Process all" refuses a chapter with an exact reason (shown per chapter, and logged as `Doubles: <series> · <chapter> not
processed [code]: ...`). Page-share refusals follow **Settings > Preferred sources > Minimum page share** (`src.min_page_pct`):
the file to keep needs at least that percent of the bytes and pages of the biggest other copy; **0 turns these two refusals
off**; an official file is exempt. These (`much_smaller`, `fewer_pages`) can be overridden by an admin with the per-chapter
"Process anyway" box in the preview (the preview then asks for a confirmation). Never overridable: `empty_keep`, `outside_root`
(a path outside the library folder), `missing_file`, `shared_path`, `repeated`, `single_file`. A file deleted by hand is dropped
from the list on the next check (the disk wins over what Kavita still lists) and Kavita is asked to rescan; each series has a
**Recheck** button that does this for one series.

## Moving chapters: rename or copy

Each chapter is moved by `atomic_move` (`pipeline/moves.py`): it is renamed (or copied) to a hidden temp name inside the
library folder and then swapped in with `os.replace`, so Kavita never sees a half-written file and the source is only
deleted after the destination is complete.

* **Same mount**: `os.rename`, instant. If the series name must change (alias, see Renamed series) the temp file is rewritten
  once before the swap.
* **Different mounts** (`EXDEV`, for example `/suwayomi/downloads` and `/manga` bind-mounted separately from one NFS share):
  the file is copied. When the series name must change this is done in **one streaming pass**: every page is copied as the
  raw compressed bytes (no decompress/recompress, no CRC pass) and only `ComicInfo.xml` is rewritten. The result is checked
  cheaply (central directory readable, same entries and sizes, the rewritten entry decompresses with a good CRC) before it is
  swapped in. In 4.0.0-rc4 and earlier this was copy, read ComicInfo, rebuild the archive, full `testzip`, about five passes over each
  file over the network.
* Up to `pipeline.move_workers` (default 4, Settings > Moving chapters) chapters of a manga are moved at once, because network
  latency, not bandwidth, dominates.
* **Put both folders under one mount** (for example `- /mnt/nas/books:/nas`, downloads at `/nas/suwayomi/downloads`, libraries
  at `/nas/manga`) and every move is a rename. At the start of a run that has chapters to move the app compares the mounts
  (`/proc/self/mountinfo`, since two bind mounts of one share report the same device number) and logs a warning with this advice.

Every run logs a timing line, and the run result (`timings`) carries the same numbers:

```
Run timings: 85 file(s): 0 renamed, 85 copied, 1275 MB at 41.3 MB/s per stream, align 0.0s (85 done while copying), 31.2s wall; decide+move 33.0s; Kavita scan wait 12.0s
```

`copy_mb_s` is per stream (copy time summed over chapters); with four workers the wall time is roughly a quarter of it.
`scan wait` is the time spent waiting for Kavita to be free for the scans. `dev/bench_move.py` reproduces the comparison with
synthetic archives.

## Event loop

The dashboard is one asyncio loop; CPU-heavy or blocking work in a handler stalls every other request (a trivial
`/service-worker.js` took 4 s while `/aliases/suggestions` ranked 75 aliases against every Kavita series). That ranking now
runs in a thread over an index built once per series list (`pipeline/similar.py`), and a watchdog logs
`Event loop was blocked for N s` when anything blocks the loop for more than a second.

## Timing

Every response carries a `Server-Timing: app;dur=<ms>` header; `/tools/*` requests are logged at INFO and anything slower
than `MM_SLOW_REQUEST_MS` (default 800) at WARNING (`manga_manager.requests`). `LOG_LEVEL` (default INFO) sets the app log level.
