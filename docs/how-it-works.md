# How it works

How a run goes from a finished Suwayomi download to a Kavita series. Setting names are the keys of the Settings page.

## One run, step by step

```
 job "pipeline": gate ticks every minute; a run is due every run.interval_minutes (15) while Suwayomi, Kavita and the
 folders are reachable. "Run now" and Re-run start one at once.
        │
        ▼
 scandir of the download root (cached by folder mtime): is any manga folder untouched for settle_seconds?
        │  nothing ready  ──►  run ends as "idle": no Suwayomi call, no Kavita call
        ▼
 Suwayomi library + categories + download queue, Kavita series (shared short-lived cache), aliases
        │
        ▼
 per manga folder:  ComicInfo <Series> ──► Suwayomi manga ──► its categories ──► library (libraries table)
        │            ──► Kavita series (alias, then name matching) ──► preferred-source and chapter-rank plan
        ▼
 atomic move into the folder Kavita already uses (temp name, then replace); replaced or redundant files go to the trash;
 one `updates` row (with undo data) and one outbox row per channel are written
        │
        ▼
 Kavita scans are collected and sent one at a time, only while Kavita is idle
 (new series: library scan, existing series: series scan)            ──► the run is over, the lock is released
        │
        ▼
 job "pipeline-followup" (every 2 minutes, only does something when work is pending):
   wait for Kavita's scans ► link new series to their updates ► restore read progress ► upload Suwayomi covers
        │
 job "media" (every minute, only while chapters are being watched): wait for Kavita's scans ► read Media Issues ►
   repair the moved CBZ files Kavita lists (pages re-saved as PNG, original to the trash) ►
   scan the series again ► a second look one scan later: still listed = one ntfy alert, never a second repair
        │
 job "outbox" (every minute): deliver ntfy / Discord messages, retry with backoff, digest, quiet hours
```

Alias sync runs inside the run, in its own job every 10 minutes and after you save the category settings: manga of the
category `pipeline.official_library` (default `ADULT_OFFICIAL`) are added as aliases with an **empty** Kavita source (their
chapters stay in Suwayomi's folder until you pick the Kavita series), and manga of `pipeline.no_official_categories` (default
`ADULT`, `ADULT_COMPLETE`) without an official or uncensored version are added as "No official yet" (still processed as normal;
hidden ones are left out). Updates older than `pipeline.keep_days` are removed at the start of a moving run.

The other jobs are independent of this run: `mangaupdates` links manga to MangaUpdates and writes the publication status
to Kavita (README, "Tools > MangaUpdates"), and `source-health` reads Suwayomi's last library update and warns about a
source that keeps failing.

A series that Kavita does not have yet (no alias, no name match, no chapters in the destination folder) is **held**: the
run leaves its files where they are until it is approved on Updates or given an alias (`pipeline.approve_new`).

## Suwayomi scans

The job `suwayomi-scan` is separate from the run above. When switched on it asks Suwayomi for new chapters, manga by
manga (`fetchMangaAndChapters`), because `updateLibrary` cannot leave a source out. It follows Suwayomi's category and skip
rules, and queues for download the new chapters that Kavita lacks. Scans are due on clock times in the container `TZ`
(every `suwayomi.scan_interval_hours`, counted from midnight). Sources run in parallel (`maxSourcesInParallel`), the manga
of one source one after another. A source that fails 3 scans in a row is paused. What is downloaded is then filed by the
normal run.

Novels and fanfiction are not part of this run: the separate `intake` job files them (see README, "Novels and fanfiction").
**Simulate next run** (Updates page, `GET /api/pipeline/preview`) executes the same decisions without any write.

## Matching

A downloaded folder is matched to a Suwayomi manga by, in order: the exact ComicInfo `<Series>`, the exact folder name, then a
loose comparison of both (case, accents, punctuation and spaces ignored; Japanese/Korean characters kept). If two Suwayomi
entries share a title, the one from the same source folder wins.

The manga's Suwayomi categories pick the **library**: each enabled `manga` library has a rule (a name or a glob such as
`Regular*`, case-insensitive); an exact name beats a glob and among globs the longest wins. No match: the folder is skipped
("categories ... don't match any library") and looked at again after `pipeline.skip_recheck_seconds` or when it changes.

A Suwayomi manga is matched to a Kavita series inside the target library by name, original name or localized name (exact, then
loose), then by folder name, and finally with bracketed decorations removed (`(Official)`, `[Digital]`, `〘Official〙`,
`【Mature】` ...). That last step is only accepted when it points to a single series, so it never guesses between two
candidates. An alias is tried first. A manga whose alias has an empty Kavita source is skipped until you fill it in.

New chapters are always moved into the folder Kavita already uses for the series, so a series is never split across two folders.

### Renamed series

Kavita groups chapters by the `<Series>` name in each chapter's `ComicInfo.xml`, and Suwayomi writes the manga's *current*
title there. When a source renames a manga (for example drops "(Official)"), new chapters would carry a different name than
the existing Kavita series and Kavita would create a second series. With `kavita.align_series_name` (default on) the `<Series>`
field of the newly moved chapters is rewritten to the name Kavita already uses, as part of the move (below). Only that one field changes.

## Suwayomi API calls

GraphQL over `POST /api/graphql` (basic auth if configured). A run that has something to move asks for the library with its categories:

```graphql
query Library {
  mangas(condition: {inLibrary: true}) {
    nodes {
      id title thumbnailUrl
      source { id displayName }
      categories { nodes { id name } }
    }
  }
}
```

and the download queue (when `pipeline.check_download_queue` is on), so a manga that still has chapters `QUEUED` or `DOWNLOADING` waits for the
next run (`ERROR` and `FINISHED` entries are ignored; if the query fails, only the folder timer is
used). Suwayomi downloads a chapter's pages to its cache and writes the `.cbz` into the manga folder
at the end, so a big chapter can leave the folder unchanged for minutes; the queue covers that gap.

```graphql
query DownloadQueue {
  downloadStatus { queue { state manga { id title } } }
}
```

The Libraries page and Settings also ask `query Categories { categories { nodes { id name order default mangas { totalCount } } } }` (cached) to discover unmapped categories and to test the connection.

Covers are read from Suwayomi's `thumbnails/<id>.*` files and used as they are (the image type is detected from the
file content): the dashboard, ntfy, Discord and the Kavita cover upload all get the original file. Nothing is converted,
copied or cached. Only when a file is missing is the image asked from `GET /api/v1/manga/<id>/thumbnail`, and that
answer is not stored. 

## Kavita API calls

| Call | Used for |
|---|---|
| `POST /api/Plugin/authenticate?apiKey=…&pluginName=MangaManager` | get a JWT; renewed automatically on HTTP 401 |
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
still sent; runs never overlap (a job has one lock).

Only libraries on the Libraries page (enabled) are touched; other Kavita libraries are ignored.

## Which file wins

A chapter Kavita already has is compared by title rank (`(Official)` 1, `(Uncensored)` 2, both 3), then by the scanlator
in the file name (official > a group > unofficial), then by age (newest). Between files of one title rank both names must
state the same season, volume, number and part, and a file with less than half the pages never pushes out the other.
When in doubt both are kept and the Doubles tab lists them. See `pipeline/preferred.py`.

## Covers

Tools > Covers can tie a series to another Suwayomi manga, refresh it monthly or leave it alone.

Kavita does not use a `cover.png` in a series folder as the series cover (see [covers.md](covers.md)), so the follow-up job
uploads Suwayomi's thumbnail with the two-step upload above to every **unlocked** series of the mapped manga libraries that matches a
Suwayomi manga, and locks it (`covers.lock`). Covers you set yourself in Kavita are locked and never touched; unlock one in Kavita to get Suwayomi's again.
Novel and fanfiction covers are the EPUB's own cover as Kavita reports it.

## Where data lives

| Place | What |
|---|---|
| PostgreSQL schema `mm4` | `libraries`, `settings`, `users`, `aliases`, `alias_hidden`, `ignored_items`, `updates` (with undo data), `runs`, `chapter_sources`, `cover_uploads`, `trash` (index), `outbox`, `carries`, `tool_state`, `audit_log`, `collection_*` |
| `/data/trash/<timestamp>/` | files that were replaced, dropped, overwritten or trashed by Doubles and the CBZ tools; restorable until the retention job purges them (`dc.trash_retention_days`) |
| `/data/cbz-scratch/` | CBZ editor uploads (wiped on the first use after a start) |
| `/config/frames/` | optional decorative cover frames (`adult/`, `hentai/`, `mature/`) |
| stdout | logs (`docker logs`); there is no log file |

The signing secret for sessions and cover links is a row in `settings` (`_ui.session_secret`), so it survives restarts and
is part of a `pg_dump`. Deleting `/data` loses only trash and scratch files.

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
  swapped in.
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
