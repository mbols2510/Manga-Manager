# Manga Manager 4

One self-hosted dashboard that connects **Suwayomi** (the downloader) to **Kavita** (the reader). It moves finished
Suwayomi downloads into the right Kavita library, scans, keeps covers right and tells you about it (ntfy, Discord).
It also finds double chapters, fills collections, edits CBZ metadata, joins split chapters and files novels and
fanfiction. One container, one login, one PostgreSQL database; everything except the connection addresses is configured
in the browser.

Version 4 is a rewrite of 3.x: FastAPI with async clients, SQLAlchemy/Alembic and server-rendered htmx pages. Data from
3.6.3 can be imported (see [Migrating from 3.6.3](#migrating-from-363)).

## Contents

- [What it does](#what-it-does)
- [Quick start](#quick-start)
- [Configuration](#configuration) (environment, first login, settings)
- [Adding libraries](#adding-libraries)
- [The tabs](#the-tabs)
- [Novels and fanfiction](#novels-and-fanfiction)
- [Notifications](#notifications)
- [Performance notes](#performance-notes)
- [Reverse proxy, logging, API](#reverse-proxy-logging-and-api)
- [Migrating from 3.6.3](#migrating-from-363)
- [Backups](#backups)
- [Troubleshooting](#troubleshooting)
- [Development and testing](#development-and-testing)

## What it does

```
Suwayomi downloads (.cbz) --> Manga Manager --> Kavita libraries
       |                          |  +-- ntfy / Discord (outbox with retry)
       +-- GraphQL, thumbnails ---+  +-- PostgreSQL (aliases, history, settings, trash index, outbox)
                                  +-- dashboard + installable web app (port 8080)
```

- **Moves** finished chapters to the folder Kavita already uses for the series, with atomic moves (temp name, then
  replace), a restorable trash, **Undo** / **Re-run** per update and **Simulate next run** (a dry run that says what would
  be moved, skipped or waits, and why).
- **Scans** Kavita one request at a time, only while Kavita is idle; new series get a library scan, existing series a series scan.
- **Official and uncensored sources** replace the same chapter from a lower-ranked source, with aliases for titles that differ.
  Within one source each chapter is ranked by its scanlator: official, then a group, then unofficial.
- **MangaUpdates** says whether a manga is finished, on hiatus or cancelled; that status is written to Kavita.
- **Source health:** a message when a Suwayomi source keeps failing.
- **Keeps read progress** when a chapter file is replaced (persisted, survives a restart).
- **Covers**: every unlocked Kavita series gets the cover Suwayomi has for it.
- **Notifies** through a queue (outbox) with retry, an optional digest and quiet hours; covers in messages use signed links.
- **Tabs**: Updates, Suwayomi Library, Libraries, Aliases, and under Tools: Doubles, Missing, Deprecated, CBZ editor, Collections, Combine CBZ, Workflow; plus Settings.
- **Novels and fanfiction**: an intake folder per library; AO3 HTML saved by the AO3-track-reader userscript becomes an EPUB.
- **Roles** `admin` and `viewer`, backup/restore of aliases, libraries and settings, an audit log for workflow steps and trash actions.

## Quick start

You need Docker with Compose, a PostgreSQL server you can create a database on, a running Kavita (with an API key) and a
Suwayomi whose download folder this container can read.

```bash
mkdir manga-manager && cd manga-manager
curl -O https://raw.githubusercontent.com/mbols2510/Manga-Manager/main/compose.yaml
curl -o .env https://raw.githubusercontent.com/mbols2510/Manga-Manager/main/.env.example
$EDITOR .env      # DATABASE_URL, ADMIN_USERNAME / ADMIN_PASSWORD, KAVITA_*, SUWAYOMI_*, folders, TZ
docker compose up -d
docker compose logs -f manga-manager
```

Open `http://<host>:8080` and log in with the admin from `.env`.

The `compose.yaml` of this repository (shown in full so you can see what the container gets; `.env.example` lists every variable):

```yaml
# Manga Manager 4.5.0: download this file and .env.example, then
#   cp .env.example .env     # fill it in
#   docker compose up -d     # needs your own PostgreSQL (DATABASE_URL), a Kavita and a Suwayomi
# Dashboard: http://<host>:8080 . Log in with ADMIN_USERNAME / ADMIN_PASSWORD (used only while no user exists), then add
# libraries under Libraries. Everything except the connections below is configured in the browser (README).
services:
  manga-manager:
    image: ghcr.io/mbols2510/manga-manager:latest    # pin a version (…:4.5.0) if you do not want automatic upgrades
    container_name: manga-manager
    restart: unless-stopped
    security_opt:
      - no-new-privileges:true
    env_file:
      - .env                                      # every variable of .env reaches the app: NTFY_TOKEN, DISCORD_WEBHOOK_URL, NOVELS_*, LOG_LEVEL, FORWARDED_ALLOW_IPS, ...
    environment:
      DATABASE_URL: ${DATABASE_URL}               # postgresql://user:password@host:5432/database
      MM_DB_SCHEMA: ${MM_DB_SCHEMA:-mm4}          # 4.x tables live here; 3.x used "public", so both can share a database
      ADMIN_USERNAME: ${ADMIN_USERNAME:-}         # first admin, created only while there are no users
      ADMIN_PASSWORD: ${ADMIN_PASSWORD:-}
      KAVITA_URL: ${KAVITA_URL:-}                 # addresses as this container reaches them
      KAVITA_API_KEY: ${KAVITA_API_KEY:-}         # an admin's key
      SUWAYOMI_URL: ${SUWAYOMI_URL:-}
      SUWAYOMI_USERNAME: ${SUWAYOMI_USERNAME:-}  # only when Suwayomi uses basic auth
      SUWAYOMI_PASSWORD: ${SUWAYOMI_PASSWORD:-}
      PUID: ${PUID:-1000}                         # files are written as this user and group (0 is refused)
      PGID: ${PGID:-1000}
      UMASK: "002"
      TZ: ${TZ:-Europe/Brussels}                  # quiet hours, digest hour and log times
    ports:
      - "${WEB_PORT:-8080}:8080"                  # the container always listens on 8080
    volumes:
      - ./data:/data                                                    # trash (/data/trash) and the CBZ editor's scratch folder; logs go to docker logs
      - ./config:/config                                                # optional cover frames (/config/frames); config.yml only for the 3.x import
      - ${BACKUP_DIR:-./backups}:/backups                               # scheduled backups (Settings > Scheduled backup)
      # Suwayomi's downloads and the Kavita libraries should be on ONE mount for instant moves: with a NAS, mount the
      # parent once (for example /mnt/nas/books:/nas) and use /nas/suwayomi/downloads/mangas and /nas/manga in Settings
      # and Libraries. Two separate bind mounts of one share make every chapter a network copy (README, "Performance notes").
      - ${SUWAYOMI_DOWNLOADS:-./suwayomi-downloads}:/suwayomi/downloads  # Suwayomi's download folder (mangas/ and thumbnails/ inside)
      - ${MANGA_ROOT:-./manga}:/manga                                   # Kavita library folders
      # - ${NOVELS_INPUT:-./novels}:/novels                             # optional: novel / fanfic intake folders (Libraries > Intake folder)
```

| Container path | Purpose |
|---|---|
| `/data` | the restorable trash (`/data/trash/<timestamp>/`) and the CBZ editor's scratch folder. Logs go to stdout (`docker logs`), not to a file. |
| `/config` | optional decorative cover frames (`/config/frames/`) and, for the 3.x import only, `config.yml` |
| `/suwayomi/downloads` | Suwayomi's download folder (contains `mangas/` and `thumbnails/`) |
| `/manga` | the Kavita library folders (see [Performance notes](#performance-notes): keep them on the same mount as the downloads) |
| `/novels` | optional intake folders for novels and fanfiction |

The container drops privileges to `PUID:PGID` (it refuses 0) and files it writes get `UMASK` (the compose file sets `002`).
The image runs on amd64 and arm64 and has a health check on `GET /health`.

Tables are created (and upgraded on every start) in the PostgreSQL schema `MM_DB_SCHEMA`, default `mm4`. For a database
that 3.x never used you may set `MM_DB_SCHEMA=public`; keep `mm4` when you are going to import 3.x data from `public`.

### First login and the bootstrap admin

On start the app creates one account, role `admin`, from `ADMIN_USERNAME` / `ADMIN_PASSWORD`, but only while the `users`
table is empty. Changing these variables later does nothing. Passwords are stored as scrypt hashes; sessions are signed
cookies (30 days) with a CSRF token on every change; failed logins are throttled (8 per 10 minutes for an address and user name).

There is no user management page in 4.0. Accounts come from the bootstrap admin and from `import-v3` (3.x accounts keep
their passwords: the first 3.x account and the accounts listed in `config.yml` become admins, the rest viewers). To add
a viewer or reset a password by hand, make a hash with the app's own function and write it to the database:

```bash
docker compose exec manga-manager python -c "from manga_manager.app.security import hash_password; print(hash_password('a-long-password'))"
# then, in psql:  INSERT INTO mm4.users (username, password_hash, role) VALUES ('anna', '<hash>', 'viewer');
#                 UPDATE mm4.users SET password_hash = '<hash>' WHERE username = 'admin';
```

Roles: a **viewer** can open every page (read-only: no buttons that change anything, no Libraries editor, no export) and
read the JSON API; an **admin** can change everything. Secrets (the ntfy tokens and Discord webhooks) are never returned: the
Settings page, `GET /api/settings` and the backup file show a saved one as "set" / `***` and an unset one as empty.

## Configuration

Two layers:

1. **Environment** (`.env`, passed to the container by `env_file`): the connections and a few process options.
2. **The database** (the Settings and Libraries pages): everything else. Saved settings take effect on the next run
   (the config is rebuilt per run; the series cache lifetime and the cover frames apply immediately), no restart.
   `config.yml` is **not** a source of truth any more: it is only read by the 3.x import.

### Environment variables

Every variable the code reads (`manga_manager/app/config.py`, `settings_store.py`, `app/__main__.py`), with the value
`.env.example` suggests. Only the first block is required.

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | none (required) | `postgresql://user:password@host:5432/database`. As an alternative the 3.x style `POSTGRES_HOST`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, `POSTGRES_PORT` still work. |
| `MM_DB_SCHEMA` | `mm4` | schema for the 4.x tables |
| `ADMIN_USERNAME`, `ADMIN_PASSWORD` | empty | bootstrap admin, used only while there are no users |
| `KAVITA_URL`, `KAVITA_API_KEY` | empty | Kavita address as this container reaches it, and an admin API key (needed for the scan-busy check) |
| `SUWAYOMI_URL`, `SUWAYOMI_USERNAME`, `SUWAYOMI_PASSWORD` | empty | Suwayomi address; the login only when Suwayomi uses basic auth |
| `KAVITA_PUBLIC_URL` | empty | address of Kavita in your browser; Updates links open it (the setting *Public Kavita address* wins) |
| `SUWAYOMI_PUBLIC_URL` | empty | address of Suwayomi in your browser; links to a manga open it (the setting *Public Suwayomi address* wins) |
| `WEB_PUBLIC_URL` | empty | public https address of this dashboard, used by notifications (the setting *Dashboard link in messages* wins) |
| `NTFY_ENABLED`, `NTFY_URL`, `NTFY_TOKEN`, `NTFY_TOPIC` | true, empty, empty, `Manga_Updates` | ntfy; used only while Settings holds no value of its own |
| `DISCORD_ENABLED`, `DISCORD_WEBHOOK_URL` | true, empty | Discord, same rule |
| `DISCORD_EMOJI_NEW`, `DISCORD_EMOJI_REPLACED`, `DISCORD_EMOJI_DUPLICATE` | empty | custom emoji codes for Discord cards |
| `NOVELS_NTFY_TOPIC`, `NOVELS_NTFY_URL`, `NOVELS_NTFY_TOKEN`, `NOVELS_DISCORD_WEBHOOK_URL` | empty | separate destination for novels and fanfiction (empty = the manga ones) |
| `SERIES_CACHE_TTL` | `60` | seconds Kavita/Suwayomi answers are reused; a value saved in Settings replaces it |
| `MM_DATA_DIR` | `/data` | trash and scratch folder |
| `MM_AUTO_MIGRATE` | `true` | run the database migrations on start; set `false` only if you run Alembic yourself |
| `MM_FRAMES_DIR` | `/config/frames` | decorative cover frames for the 18+ libraries |
| `COVER_FONT_DIR` | empty | extra folder searched for fonts when drawing EPUB covers (the image ships `fonts-noto-cjk` and `fonts-dejavu-core`) |
| `LOG_LEVEL` | `INFO` | log level of the app (`WARNING` quiets job results and request timings) |
| `MM_SLOW_REQUEST_MS` | `800` | requests slower than this are logged at WARNING |
| `FORWARDED_ALLOW_IPS` | `*` | which proxy addresses may set `X-Forwarded-*` (see [Reverse proxy](#reverse-proxy-logging-and-api)) |
| `PORT` | `8080` | port inside the container; leave it, change `WEB_PORT` instead |
| `PUID`, `PGID`, `UMASK`, `TZ` | `1000`, `1000`, `002` (compose), `Europe/Brussels` | user, group, file mode mask and time zone (quiet hours, digest hour and log times use `TZ`) |
| `WEB_PORT`, `SUWAYOMI_DOWNLOADS`, `MANGA_ROOT`, `NOVELS_INPUT` | `8080`, `./suwayomi-downloads`, `./manga`, `./novels` | used by `compose.yaml` only (host port and host folders) |
| `MANGA_MANAGER_CONFIG` | `/config/config.yml` | where the 3.x import looks for `config.yml`; the frames folder is `frames/` next to it |

Variables only the 3.x code (`serve-legacy`) reads, such as `WEB_INSECURE_NO_AUTH`, `DC_MANGA_ROOT` and `${VAR}` references
inside a 3.x `config.yml`, are not part of 4.x.

### Settings page

Settings > **Connections** shows a live status card for Kavita, Suwayomi, ntfy, Discord, the database and the folders
(version, answer time, error detail; re-checked every minute). Connection *addresses* are not editable here: they come
from `.env`. The groups below it, with the keys they store (also visible through `GET /api/settings`):

| Group | What it controls |
|---|---|
| Schedule | `run.enabled`, `run.interval_minutes` (default 15): how often downloads are looked for |
| Moving chapters | `pipeline.settle_seconds` (120), `wait_for_whole_manga`, `check_download_queue`, `extensions`, `skip_recheck_seconds`, `housekeeping_minutes`, `keep_days` (14), `move_workers` (4) |
| Official versions | `pipeline.official_library` (default `ADULT_OFFICIAL`), `pipeline.no_official_categories` (default `ADULT, ADULT_COMPLETE`); names are case-insensitive and accept `*` |
| Kavita scans | `kavita.align_series_name`, `new_series_timeout` (300), `scan_delay` (10), `scan_bulk_enabled` (off), `scan_bulk_threshold` (5), `scan_poll_interval` (15), `scan_wait_timeout` (1800) |
| Preferred sources | `src.enabled`, `src.auto_detect`, `src.min_page_pct` (60; 0 turns the page-share refusals off) |
| Covers | `covers.enabled`, `covers.lock`, `covers.write_file`, `covers.file_name` |
| Notifications | ntfy URL/topic/token, Discord webhook and emoji, novels destination, `notify.dashboard_url`, `notify.digest`, `notify.quiet_hours`, `notify.delay_seconds` (10); status of the queue; test buttons; **Retry failed** |
| Updates page | `kavita.public_url`, `ui.blur_categories` (default `hentai*`), `ui.mature_categories` (default `adult*, hentai*`) |
| Paths and cache | `paths.suwayomi_downloads`, `paths.suwayomi_thumbnails`, `cache.series_ttl_seconds` |
| Doubles, Missing chapters, CBZ editor and collections | the settings of those tabs (see below) |
| Backup, Migrate from 3.x | export/import of aliases, libraries and settings; the 3.x importer |

**Secrets** (ntfy token, Discord webhook, the novels token and webhook) are write-only on the page: it shows only whether
one is set and where it comes from (saved, or the environment), an empty field keeps the stored value, and they are never
exported or imported by the backup. **Public URLs**: two addresses matter, and they are separate settings. *Public Kavita
address* (`kavita.public_url`) is where Updates cards link to; *Dashboard link in messages* (`notify.dashboard_url`) is the
public https address of this dashboard that notifications link back to and that ntfy/Discord load covers from, so it must be
reachable from the internet, not just your LAN.

**Folders**: *Suwayomi downloads folder* is the folder that holds the source folders, normally `.../downloads/mangas`, as
this container sees it; empty means `/suwayomi/downloads/mangas`. *Suwayomi thumbnails folder* empty means
`/suwayomi/downloads/thumbnails`. With the compose file above you can leave both empty.

## Adding libraries

A **library** maps a Suwayomi category rule to a Kavita library and a folder: manga in Suwayomi categories that match the
rule are moved into that folder and Kavita library. They live in the database; nothing is written to a file.

1. Settings > Connections: both Kavita and Suwayomi should show *ok* (admins can press *Test*).
2. Open **Libraries**. At the top, **Unmapped** lists Kavita libraries that no mapping uses and Suwayomi categories that no
   rule matches (the nav shows a badge with the count). A Suwayomi category and a Kavita library with the same name are one
   item.
   - **Approve** opens a form pre-filled with the category as the rule, the Kavita library and (when Kavita reports one) its folder.
   - **Ignore** hides an item you never want to map (the Suwayomi category `Default` starts out ignored); *Stop ignoring* brings it back.
3. Or press **Add library** and fill in the rule (an exact category name such as `Regular`, or a glob such as `Regular*`
   or `Adult*`; case-insensitive; an exact name beats a glob, among globs the most specific wins), the Kavita library id,
   the folder as *this container* sees it, the type and an optional notification topic.
4. The folder is checked while you type: it must exist and be writable, and a hint appears when it is on another mount than the Suwayomi downloads. A folder that disappears later (an unmounted share) makes the connection guard report *Folders* as down and **pauses scheduled runs** until it is back or the library is switched off.
5. Types: `manga` (fed from Suwayomi), `novel` and `fanfic` (fed from an *Intake folder*, see below).

Libraries can be switched off (kept but ignored) or deleted (files are untouched). A manga whose categories match no
enabled library is skipped and reported as such. **Import from config.yml** reads only the `libraries:` section of a 3.x
config (a category `Regular` becomes the rule `Regular*`, as 3.x matched prefixes); use `import-v3` for everything else.

## The tabs

The nav has **Updates**, **Suwayomi Library**, **Libraries**, **Aliases**, **Tools** and **Settings**; Tools holds the tabs Doubles, Missing,
CBZ editor, Collections, Combine CBZ and Workflow.

### Updates

The feed of what was moved: cards with cover, series, chapters (each marked new, replaced or duplicate), library and time,
filters (library, manga/novels, new series / new chapters, search), infinite scrolling and a spotlight for a new series.
While a run files manga the run bar shows a progress bar (for example *Sorting 12 of 40*), the current title and the step (sorting, Kavita scan, follow-up); afterwards it keeps the last sort's result (sorted, failed, time). **Run now** (admin) starts a run. Covers of the 18+ libraries are framed and the blur
libraries are veiled until tapped. Each card has, for admins:

- **Undo**: puts the moved files back in the download folder and restores any file they replaced from the trash. A file
  that changed since the move is left alone. The card is marked *Undone*.
- **Re-run**: undo, then run the pipeline again so the chapters are picked up afresh.

Updates older than *Keep updates for (days)* (14) are removed, and with them the undo data.

### Suwayomi Library

Every manga in your Suwayomi library with its cover, its Suwayomi categories and its source, as a cover grid or a compact
list. Filter by library (category), source, or *deprecated sources only*, to see what to migrate first. A title opens the
manga in Suwayomi.

### Simulate next run

Updates > **Simulate next run** shows what the next run would do without moving, scanning, writing or uploading anything:
per folder *move*, *wait* or *skip*, with the reason (not found in the Suwayomi library, waiting for its Kavita source,
Suwayomi still has chapters queued, categories match no library, skipped by a workflow step, every chapter already exists
from a higher-ranked source ...), plus what is waiting in the intake folders. It needs Kavita and Suwayomi reachable.

### Aliases

An alias maps a Suwayomi title to the Kavita series name (and a source type: normal, official, uncensored, both), for
manga whose names differ. Add one from the form (the Kavita side suggests similar series, ignoring decorations such as
`(Official)`, `(Uncensored)`, `[Digital]`) or from a card. Filters: *No official yet*, *Missing alias*, *Missing Kavita
source*, *Done*, *Hidden*. A scheduled job (`alias-sync`, every 10 minutes and after you save the category settings) keeps
two lists filled without anyone moving a file:

- manga in `pipeline.official_library` get an alias with an **empty** Kavita source ("pending"): nothing of that manga is
  moved until you set the Kavita series (stale downloads stay in Suwayomi's folder);
- manga in `pipeline.no_official_categories` are listed as *No official yet*, a to-do list; they are still moved normally.
  You can hide a manga from that list and restore it from *Hidden*.

Titles with `(Official)`, `(Uncensored)` or both are preferred sources. Every incoming chapter is compared with the file
Kavita has for that number: first by this title rank, then by the scanlator in the file name (official > a group >
unofficial). The better file wins and the other goes to the trash; between two equal files the newest wins. Between
files of the same title rank both names must say the same season, volume, number and part, else both are kept; files
that differ in a part, season, volume or extra are always different chapters. A file with fewer than `src.min_page_pct`
percent (between equal title ranks at least 50 %) of the other's pages never pushes it out: both are kept, and `src.enabled` off keeps both always. **Move chapters** (reprocess)
moves chapters that were filed under the Suwayomi name into the Kavita series folder after you added an alias.

### Libraries

See [Adding libraries](#adding-libraries). Rows show the rule, Kavita library id, folder, type and warnings (folder
missing, not writable, on another mount than the downloads).

### Tools > Doubles

Kavita chapters that have more than one file. A scan (`dc-scan`, every `dc.scan_interval_minutes`, 15) lists them per
series. Per chapter an admin keeps one file and the others go to the trash (restorable until
`dc.trash_retention_days`, 7; 0 = until you empty it). **Process all** previews every chapter with the default choice
(official file, else the newest) and applies it in the background, one Kavita rescan per series; a series can also be
processed on its own, and each series has a **Recheck** button (a file you deleted by hand disappears even before Kavita
rescans: the disk wins). Every file is checked first and a chapter is refused, with its exact reason shown and logged, when:
the file to keep is empty (`empty_keep`), a file is outside the library folder (`outside_root`), missing on disk
(`missing_file`), listed twice (`repeated`, `shared_path`) or fewer than two files remain (`single_file`); and, when it is
not the file you chose by hand, when it has less than **Settings > Preferred sources > Minimum page share** percent of the
bytes (`much_smaller`) or pages (`fewer_pages`) of the biggest other copy (an official file is exempt; 0 turns these two
off). Only those two can be overridden by an admin with *Process anyway*. The same trash is used by the pipeline and Combine CBZ.
Optional: `dc.auto_resolve` settles doubles right after a manga is moved (same rules; refused chapters stay for review) and
a weekly ntfy digest (`dc.notify_*`, topic `Double_Chapters`).

### Tools > Missing

Kavita manga series with gaps in the whole chapter numbers between the lowest and highest one (decimals, chapter 0,
volume-only files and specials are ignored; a file covering a range counts for the range). Checked every `miss.interval_hours`
(6) and on **Check now**, for the libraries in `miss.library_ids` or every enabled manga library; failed series keep their
previous result. Ignore a series per row (and un-ignore it). A **weekly digest** goes out through ntfy like the doubles
digest (`miss.notify_weekday`, `miss.notify_hour`, `miss.topic`, empty uses the doubles topic, `miss.notify_always`); it
lists the gaps per series and what is new since last week.

### Tools > Stale

Manga in the Suwayomi categories listed in `stale.categories` (default `REGULAR`, `ADULT`; names are not case sensitive,
globs work) with no new chapter for `stale.months` (6). Checked every `stale.interval_hours` (24) and on **Check now**.
The source does not matter: entries with the same title (or the same Alias) from different sources and categories count
as one manga, and the newest upload date of any of their chapters decides. Looking at every chapter, not just the
highest number, keeps a manga off the list when an official version of an older chapter was uploaded recently. Read-only,
oldest first, with a link to the manga in Suwayomi.

### Tools > Deprecated

Sources to move away from: the ones whose extension Suwayomi marks obsolete, and sources that are no longer installed.
Each lists its manga and links to the filtered Suwayomi Library. When there is something to report, an ntfy message is
sent weekly (`depr.notify_weekday` 0 = Monday, `depr.notify_hour` 9, topic `depr.topic`, empty = the doubles topic).

The same tab lists **failing sources**. After each library update in Suwayomi, a source with at least
`health.min_failed` (3) and 30 % of its manga failing, two updates in a row, is reported once by ntfy (`health.topic`),
and once more when it works again.

### Tools > MangaUpdates

Every manga (entries with the same title or alias count as one) is looked up on [MangaUpdates](https://www.mangaupdates.com/),
which is credited as the source of that data. A series links itself only when exactly one non-novel hit has that title or
alternative title; the tab lists the others with candidates, takes a pasted series address, or lets you mark a manga as
not listed. At most `mu.max_per_run` (100) lookups per `mu.interval_hours` (1), one request at a time at least 1.5 seconds
apart, honouring `Retry-After`; finished series are refreshed monthly, others weekly. `mu.enabled` off sends nothing.

With `status.sync` on, the publication status is written to the Kavita series and locked: Ongoing, Hiatus, Cancelled,
**Completed** (finished and every chapter is here) or **Ended** (finished, chapters missing). MangaUpdates wins over
Suwayomi's status. A status you locked in Kavita yourself is left alone. The Stale tab uses the same data to say why a
manga is quiet.

### Tools > Official

For sources that add the official version of a chapter later (tag `official` next to `unofficial` in Suwayomi, for
example MangaFire). Turn **Ignore re-uploaded chapters** ON in Suwayomi, so an extension update no longer downloads
every chapter again, and let this tab download only the chapters that **became official** afterwards: the tag of a chapter
flipped, or an official entry appeared next to an unofficial one with the same number. The replacement of the
unofficial file is the normal pipeline's job (Doubles keeps the official file, the other goes to the trash).

No bulk downloads, by design: the first time a manga is seen it is only recorded (every chapter and its tag); a series
added to the Suwayomi library less than `upgrade.grace_days` (7) ago is only recorded too, so it never downloads twice
while its first download is running (older series have no such wait); official chapters that were never unofficial are left to Suwayomi's own rules; at most
`upgrade.max_per_run` (10) chapters are queued per run; a manga that still has chapters in Suwayomi's download queue is
skipped for that run. Only sources matching `upgrade.sources` (default `MangaFire*`, globs, not case sensitive) are
touched. **Preview** shows what a run would queue without queueing anything; **Run now** queues it. Scheduled every
`upgrade.interval_hours` (6).

### Tools > Thumbnails

Suwayomi stores a cover as `<manga id>.<ext>` in its thumbnails folder (Settings > Suwayomi thumbnails folder; the folder
name is matched without regard to case). When that id is no longer known to Suwayomi (`thumbs.scope` = `database`, or no
longer in the library with `library`) the file is an orphan. Orphans are moved to `/data/thumb-trash/<date-time>/`, can be
restored there, and are deleted after `thumbs.keep_days` (14). Only files named `<digits>.jpg|png|webp|gif|...` are
considered (`@eaDir`, `Thumbs.db` and other clutter are ignored), files younger than an hour are left alone, and a run
is refused when Suwayomi returns no ids or when more than `thumbs.max_percent` (50) of the files would go. Runs every
`thumbs.every_days` (7); **Preview** and **Clean up now** are on the tab.

### Tools > Media issues

Kavita lists a CBZ under **Media Issues** when it cannot read one of its pages, most often because the pages have an image
extension Kavita does not support. After a run has moved chapters and Kavita has scanned them, Manga Manager reads that list
(`/api/Server/media-errors`) and repairs every CBZ it just moved that is listed: each page is re-saved as a real PNG (same
name, `.png` extension, so the reading order is unchanged), `ComicInfo.xml` is kept and everything else is dropped. The
original goes to the trash (restore it on the Doubles tab). The series is then scanned again; Kavita drops the Media Issues entry of a file it can
read again by itself, so the list is not cleared. Each file is tried once: one that is still
listed after the second scan, or cannot be repaired (for example a page that does not decode), is left alone and reported
in the log, on the tab and by ntfy (`media.notify`, topic `media.topic`). The automatic part is `media.auto_fix` (on); the tab
lists the CBZ files currently in Media Issues and has **Fix now** for all of them.

### Tools > CBZ editor

Upload `.cbz` files (scratch folder; largest upload `cbz.max_upload_mb`, 2048), edit every simple ComicInfo v2.1 field,
run **bulk operations** (set a value, number files with start/step/zero padding, regex replace; at most 20 operations on
2000 files) with a preview. Archives are treated as untrusted: nothing is extracted to disk, names, sizes and entry counts
are capped. Uploaded files are downloaded (one file or a zip). Files you **pick from a library** (library, series folder,
tick the chapters) are written straight back into the library when you save or apply an edit: the old file goes to the
trash (restoring it on the Doubles tab swaps the two back) and Kavita rescans the series. Nothing is written when the
library file changed since you picked it, or while the pipeline or a merge runs; the edit then stays in the editor with a
**Save to library** button. Loading the page empties the editor (the browser warns first about edits not yet saved or
downloaded), also in another tab of the same server.

### Tools > Collections

Rules that file Kavita series into Kavita collections: keywords matched against genres, tags, name, author, publication
status, age rating or library (`contains`, `exact` or `regex`), optionally *remove when stale* (only series the rule itself
added are ever removed), and *first matching rule only*. Runs every `col.interval_hours` (24) over the libraries in
`col.library_ids` (empty = every series), on **Run now** (also dry-run and a single rule), and keeps the last 50 runs.
A summary goes to the ntfy topic `col.topic`.

### Tools > Combine CBZ

Finds chapters that were downloaded in parts (`12.1` + `12.2`, `12a` + `12b`, `12 Part 1` + `12 Part 2`) by file name,
shows each group with page counts and warnings, and merges the parts into one CBZ on approval: the merged file is written
next to the parts under a temporary name, verified (CRCs, page order, ComicInfo number and page count), linked into place,
and only then the parts go to the trash (everything is rolled back if one cannot). A manual mode merges files you pick.
Kavita is rescanned afterwards. Nothing is trusted from the browser except a group id.

### Tools > Workflow

The real pipeline drawn as a graph (schedule, folder scan, Suwayomi/Kavita read, alias sync, queue and settle check, match,
route, move, record, doubles, scan, follow-up, covers, notification queue) with the last run, the connection guard and the
queue depth. Admins can edit a few real settings on the nodes (`run.*`, settle time, queue check, align series name,
preferred sources, scan delay and bulk scans, covers, `dc.auto_resolve`; *Reset* restores the defaults) and add **extra
steps**:

| Step | Where | What it does |
|---|---|---|
| Skip category | before a manga is moved | leaves a category or library alone |
| Webhook | after each manga / end of run | POSTs JSON (`anchor`, `title`, `category`, `chapters`, `count`, `new`, `destination`, ...) |
| Extra notification | after each manga / end of run | an ntfy message to another topic, with `{placeholders}` |
| Run command | after each manga / end of run | runs a command (split like a shell, but **no shell**), details as `MM_*` environment variables, 30 s timeout |

A failing step never stops a move. Every step run, edit and reset leaves a row in the **Audit log** section at the bottom of the Workflow tab (which also lists trash and Doubles actions).

### Settings and backup

See [Settings page](#settings-page). **Backup** downloads one JSON file with aliases, hidden titles, libraries and settings
(no users, history or secrets); **Import** has a *Preview only* box, adds or updates (never deletes) and imports a library
whose folder is missing here switched off. The same exist as `GET /api/backup/export` and `POST /api/backup/import?dry_run=true`.

## Novels and fanfiction

Give a library of type `novel` or `fanfic` an **Intake folder** (Libraries > edit; mount it, for example `/novels/...`).
The `intake` job (every 60 s, silent and API-free when nothing is waiting) files what other tools drop there into the
library's Kavita folder, scans Kavita, records an update (filter *Novels*) and queues a notification on the library's
topic or the novels destination.

- `novel`: `<intake>/<Series>/*.epub` is filed as `<library>/<Series>/*.epub`.
- `fanfic`: also AO3 "Download > HTML" files saved by the AO3-track-reader userscript (`<intake>/[<folder>/]*.html`) are
  converted to a valid EPUB 3 with the metadata read from the HTML (title, authors, summary, tags, language, series and
  part number) and filed as `<library>/<Series or work>/[NN - ]<title>.epub`. Embedded images are kept, remote images are
  never fetched. The EPUB gets a generated cover (the red AO3 / Calibre card with title and author; CJK, Cyrillic and Greek
  titles render with the fonts in the image). **The HTML original is deleted once the EPUB is in place**; a file that
  cannot be converted goes to `<intake>/.failed/` and the update is not recorded for it. Ready-made `.epub` files are filed as novels.
- A folder or file is only touched once nothing in it changed for `pipeline.settle_seconds` and no temp file (`.part`,
  `.tmp`, `.crdownload` ...) is in it; files are written as `.part` and renamed, so Kavita never sees half a file. The
  destination folder of a series Kavita already knows is reused; the same file name is overwritten and the old one goes to the trash.
- Novel and fanfiction covers in notifications and on the Updates page are Kavita's series covers.

## Notifications

Every update is first written to the **outbox** table and then delivered by the `outbox` job, so an ntfy or Discord outage
delays a message instead of losing it and never pauses file moves. A failed delivery is retried after 1, 2, 4 ... minutes
(capped at 1 hour); after 8 attempts the message is marked failed and **Retry failed** (Settings > Notifications) queues
it again. Settings > Notifications shows pending/failed/sent and the last error, and sends a real **test message** / **test
card** and explains HTTP errors (a 403 from ntfy names the missing token).

- **Digest** (`notify.digest`): messages for the same ntfy topic or Discord webhook that are due at the same time go out as one list.
- **Quiet hours** (`notify.quiet_hours`, for example `22:00-07:00`, container `TZ`): messages stay queued until the window ends.
- **Pacing**: `notify.delay_seconds` between ntfy messages.
- **Signed cover links**: ntfy (phone app) and Discord load covers without a login, so messages carry links like
  `<dashboard link>/thumb/<id>.png?s=<signature>` (Suwayomi cover) and `/kcover/<id>.png?s=<signature>` (Kavita cover, for
  novels). The signature is an HMAC over the kind and id with a secret stored in the database, so links survive restarts, do not expire
  and cannot be used for another id; a wrong or missing signature without a session gets a plain 404. Without *Dashboard link
  in messages* there is no cover in the message.
- Tool digests and Workflow notifications use the same queue.

## Performance notes

- **Idle runs are almost free.** One cheap `scandir` of the download folder (cached by folder mtime) decides whether
  anything is ready; if not, no Suwayomi or Kavita call is made. Kavita and Suwayomi answers share one short-lived cache
  (`SERIES_CACHE_TTL` / *Series cache lifetime*, 60 s).
- **The slow parts are deferred.** A run only moves files and queues scans; linking new series, carrying read progress and
  covers happen in the `pipeline-followup` job (every 2 minutes, a pure database check when nothing is pending), so the run
  lock is released as soon as the files are moved. Each job only needs the connections it uses (moving: Suwayomi, Kavita and
  the folders; the outbox needs none).
- **Mount the share once.** `rename()` between two bind mounts fails with `EXDEV` even when both come from the same NFS/SMB
  share, so every chapter is then *copied* over the network (and, for an alias, rewritten): 85 chapters of 15 MB took over five
  minutes. Mount the parent folder once and put the downloads and the libraries below it, for example
  `- /mnt/nas/books:/nas` with Suwayomi's downloads at `/nas/suwayomi/downloads` and Kavita's libraries at `/nas/manga`, then
  set *Suwayomi downloads folder* to `/nas/suwayomi/downloads/mangas`, *Suwayomi thumbnails folder* to
  `/nas/suwayomi/downloads/thumbnails` and the library folders to the `/nas/manga/...` paths. Moves are then instant renames.
  The app compares the mounts (via `/proc/self/mountinfo`) on every run that has chapters to move and logs a warning naming
  both; the Libraries page shows the same hint.
- **Copies are still fast enough.** When a copy is needed, a chapter that must get a new series name is copied and rewritten in
  **one streaming pass** (pages as raw compressed bytes, only `ComicInfo.xml` rewritten, then a cheap check), and
  `pipeline.move_workers` chapters (default 4) move at once. Every run logs a `Run timings:` line (MB/s per stream, align
  time, wall time, Kavita scan wait) and the run result carries the same numbers.
- **Kavita scans are polite**: one at a time, `kavita.scan_delay` apart, only while Kavita is idle; optional bulk mode sends
  one library scan when more than `scan_bulk_threshold` series of a library changed.
- Page loads: tools pages render without waiting for Kavita (cached, 1.5 s cap), covers load lazily and at most 4 Kavita cover
  requests run at once. A watchdog logs `Event loop was blocked for N s` when something blocks the async loop for more than a second.

## Reverse proxy, logging and API

- **Reverse proxy** (Traefik, Caddy, nginx): terminate https there and forward to port 8080. uvicorn trusts
  `X-Forwarded-Proto/For` from any address by default (`FORWARDED_ALLOW_IPS=*`) because the container is normally only
  reachable through the proxy; set `FORWARDED_ALLOW_IPS` to your proxy's address(es), comma separated, to narrow it. Without
  trusted forwarded headers an https site is seen as http (wrong cookie flags, login throttling by the proxy's address).
  The session cookie is `Secure` when the request arrived over https. Notifications need the public address in
  *Dashboard link in messages*. The dashboard has no sub-path setting; serve it on its own host name. The interactive API
  docs (`/docs`, `/openapi.json`) describe the API only and need no login.
- **Installable web app**: open the dashboard over https and use *Install app* / *Add to Home Screen*. Only public static
  files are cached by the service worker; account pages, covers and API responses never are. If a browser shows an old
  look after an upgrade, reload twice.
- **Logging**: all logs go to stdout (`docker compose logs manga-manager`). `LOG_LEVEL` sets the app level (default `INFO`,
  which includes job results and `/tools` request timings; `WARNING` quiets them). Every response has a `Server-Timing:
  app;dur=<ms>` header, and requests slower than `MM_SLOW_REQUEST_MS` (800) are logged at WARNING by `manga_manager.requests`.
- **Jobs**: `pipeline` (gate ticks every minute, runs every `run.interval_minutes`), `pipeline-followup` (2 min), `outbox` (1 min),
  `intake` (1 min), `alias-sync` (10 min), `dc-scan`, `dc-trash` (hourly), `dc-digest` (10 min check), `missing`,
  `collections`, plus `refresh-series-cache` (manual). Runs are recorded in the `runs` table.
- **JSON API** (HTTP Basic with a dashboard account; GET = any role, changes = admin): `GET /health` (no login),
  `/api/libraries`, `/api/discovery/kavita-libraries`, `/api/discovery/suwayomi-categories`, `/api/settings`, `/api/jobs`
  (`POST /api/jobs/{name}/run`, `GET /api/jobs/runs`), `/api/pipeline/{preview,status,reprocess,preferred-preview}`,
  `POST /api/pipeline/updates/{id}/undo` and `/rerun`, `/api/aliases`, `/api/backup/{export,import}`.

## Migrating from 3.6.3

3.x keeps its tables in the `public` schema; 4.x writes to its own schema (`mm4`) in the same database, so the old data is
never modified and rollback is trivial.

1. **Back up** the database (`pg_dump`) and keep your `config.yml`.
2. Stop the 3.x container. Start 4.x with the same `DATABASE_URL`, the `/config` mount that holds the 3.x `config.yml`,
   and the same `/manga`, `/suwayomi/downloads` and `/data` mounts so paths stay valid. It creates the `mm4` tables and starts empty.
3. Log in (admin from `.env`; a 3.x admin account is only available after the import), then either press **Settings >
   Migrate from 3.x** (leave *Preview only* ticked first) or run:
   ```bash
   docker compose exec manga-manager python -m manga_manager import-v3 --dry-run
   docker compose exec manga-manager python -m manga_manager import-v3
   ```
   Options: `--source-schema` (default `public`), `-c /path/to/config.yml`, `--skip-path-check`.
4. Read the report: what was added, what was skipped (scan caches, activity feed, the Doubles trash index, collection run
   history) and the `KAVITA_URL`, `SUWAYOMI_*` values to put in `.env` (secrets are not echoed). Libraries whose folder is
   not visible from the container are imported switched off. Workflow command steps are imported switched off until you review them.
5. Check **Libraries**, **Aliases**, **Settings**, then let a run happen (or use **Simulate next run**).

What is imported: aliases (source rank, "no official yet" entries, hidden titles), update history, the last 500 runs,
chapter sources, cover uploads, users (password hashes keep working), settings (the saved ones, plus those of `config.yml`
and the notification variables when they are in the environment of the import, fill-only-if-empty), libraries from `config.yml`
(a category such as `Regular` becomes the rule `Regular*`, which matches what the old prefix match did), novel libraries,
Collections rules, Workflow steps and overrides, the Missing ignore list. Re-running adds nothing twice and never overwrites
what you changed in 4.x. The importer was tested with synthetic 3.x data, not against a production database: run the preview first.

### Rollback

Nothing in the 3.x tables changes. Stop 4.x and start the 3.6.3 image again with the old `compose.yaml`/`.env`/`config.yml`:
it carries on where it stopped. Anything done in 4.x after the import (new aliases, moves) is not copied back; the files
that 4.x moved stay where they are. To drop the 4.x data entirely: `DROP SCHEMA mm4 CASCADE;`. The 4.x image can also run
the old 3.x code with `python -m manga_manager serve-legacy` (it reads `config.yml` and the `public` tables).

## Backups

- **The database is the state.** Back it up with `pg_dump` (the schema `mm4`, plus `public` while you still need the 3.x
  tables): aliases, libraries, settings including the notification secrets, users, history, the outbox, the trash index,
  collection rules and Workflow steps are all in it.
- **Settings > Backup** is a portable JSON of aliases, hidden titles, libraries and settings, without secrets, users or
  history. Good for moving to a new install; it does not replace `pg_dump`.
- **Scheduled backup**: the same JSON is written to `backup.dir` (`/backups` in the container, `BACKUP_DIR` in
  `compose.yaml`) every `backup.every_days` day(s) after `backup.hour` (default daily, 03:00), and the oldest files are
  deleted so that `backup.keep` (14) remain. Only `manga-manager-backup-*.json` files are ever deleted. **Back up now**
  is on Settings > Backup.
- Keep `.env` (connections, bootstrap admin) and `/data/trash` (restorable files) if you care about them. Cover frames
  in `/config/frames` are only decoration.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Notifications: ntfy answers **403** | The ntfy server needs a login. Set `NTFY_TOKEN` in `.env` (compose passes it) or paste a token in Settings > Notifications, then press *Send a test message*; the card says whether a token is set and where it comes from. Then *Retry failed*. |
| Discord: HTTP 401/403/404 | The webhook address is wrong or was deleted. |
| Notifications arrive **without covers** | Set *Settings > Notifications > Dashboard link in messages* to the public https address of this dashboard. ntfy and Discord fetch signed cover links from it, so it must be reachable from the internet. |
| "category ... don't match any library" in the run result or *Simulate* | An **unmapped** Suwayomi category: add it under Libraries (Approve), or Ignore it deliberately. Rules are case-insensitive globs; `Regular` matches only `Regular`, use `Regular*` for prefixes. |
| Libraries shows a folder error | The path must be absolute, exist inside the container and be writable by `PUID:PGID`. Check the volume in `compose.yaml` and the folder's owner. While the downloads folder or the folder of an enabled manga library is missing, the guard pauses scheduled runs (Settings > Connections shows *Folders* down); a manual run still goes ahead. Fix the mount or switch the library off. |
| Run result: "not found in the Suwayomi library" | The folder's ComicInfo series / name matches no manga that is *in Suwayomi's library*. Add the manga to the library in Suwayomi. |
| A manga never moves: "waiting for its Kavita source" | It is in the official category and its alias has no Kavita series yet: Aliases > *Missing Kavita source*. |
| Chapters move but are slow, log shows a mount warning | Downloads and library are different bind mounts; see [Performance notes](#performance-notes). |
| Permission denied while moving | `PUID`/`PGID` must own or be able to write both the download and library folders; for NFS check root squash and the export's user mapping. |
| Doubles: "Process all" refuses a chapter | Read the reason on the chapter. `much_smaller` / `fewer_pages` follow *Minimum page share* (lower it, or 0 to disable) or an admin ticks *Process anyway*; `outside_root`, `missing_file`, `empty_keep`, `shared_path`, `repeated`, `single_file` are never overridable: fix the files or use Recheck. |
| Login page unstyled behind a proxy | An old 3.x service worker was cached; reload twice. Check that the proxy passes `X-Forwarded-Proto`. |
| Edit dialog buttons do nothing | Hard-reload the page (an old cached `app.js`). |
| Container exits at start: "DATABASE_URL is not set" | Set `DATABASE_URL` (or `POSTGRES_*`) in `.env`. |
| Lost the admin password | Write a new hash with the command in [First login](#first-login-and-the-bootstrap-admin). |
| Updates links open the internal Kavita address | Set *Public Kavita address* (or `KAVITA_PUBLIC_URL`). |

`GET /health` answers `{"status":"ok","version":...}` when the database is reachable.

## Development and testing

The tests need only PostgreSQL. `dev/compose.test.yml` is a throwaway stack (project `mm4-dev`, named volumes, host ports
offset by 20000) that never mounts production folders:

```bash
docker compose -f dev/compose.test.yml up -d postgres
docker compose -f dev/compose.test.yml --profile test run --rm tests
# part of the suite:   PYTEST_ARGS="tests/v4 -k libraries" docker compose -f dev/compose.test.yml --profile test run --rm tests
# in parallel:         PYTEST_ARGS="-n auto --dist loadfile" docker compose -f dev/compose.test.yml --profile test run --rm tests
# from a host Python:  TEST_DATABASE_URL=postgresql://mm:mm-test-only@127.0.0.1:25432/mm_test python -m pytest
```

`tests/` holds the 3.x suite (the legacy code is still shipped for `serve-legacy` and the importer) and `tests/v4/` the
4.x suite (it creates a throwaway schema per session). Under `pytest -n N` (pytest-xdist) every worker gets its own
database, which is what CI uses (`pytest -q -n auto --dist loadfile`). For a full stack with a real Kavita, Suwayomi and
ntfy, `dev/setup_stack.py` automates the setup (admin, libraries, sample series); see [dev/README.md](dev/README.md).

Further reading: [docs/how-it-works.md](docs/how-it-works.md) (one run, matching, moves, covers, doubles),
[docs/functions-and-workflows.md](docs/functions-and-workflows.md) (reference of every function and workflow),
[docs/covers.md](docs/covers.md), [docs/OPTIMISATIONS.md](docs/OPTIMISATIONS.md), [docs/ROADMAP.md](docs/ROADMAP.md),
[CHANGELOG.md](CHANGELOG.md).

Command line: `python -m manga_manager` (= `serve-v4`, what the container runs), `import-v3 [--dry-run]`, and the
3.x-code commands `serve-legacy`, `run-once`, `check`, `hash-password`, `import-legacy` (kept for rollback and the
importer; they read `config.yml` and the `public` tables).

## Credits

Combines Move Manga, Kavita Double Chapters, Kavita Collection Management and CBZ ComicInfo Editor.
