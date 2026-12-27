# 5.3.0: approve new series, run Suwayomi, covers in the picker

## Why
The owner wants one place to decide what enters Kavita and how Suwayomi works, without opening Suwayomi.
Adding and migrating manga stay in Suwayomi (non-goal here).

## Decisions (owner's answers)
- **Approval:** only brand-new series wait (no alias, no Kavita match, no filled folder). Files stay in Suwayomi's
  downloads; downloads keep running. Panel on Updates with cover and a count badge. "No" opens a dropdown of the
  Kavita series of that library (same as the alias form); saving makes an alias. No free text for a new name, no ignore.
  Manga only (not novels or fanfiction).
- **Scans:** Manga Manager owns the schedule (every N hours, on clock times counted from midnight) and turns Suwayomi's own timer and auto-download off.
  Suwayomi's skip rules (category include/exclude, not started, completed, unread) are read and obeyed.
  A source switched off is not scanned and nothing is queued from it. Scan now: whole library, one source, one manga.
  A source whose manga all fail in 3 scans in a row is paused and a notification is queued.
- **Downloads:** only chapters that a scan found and that Kavita lacks (official / uncensored sources are queued
  even when the number exists, preferred-source rules decide). Queued in the order found.
- **Extra controls:** download queue (start, stop, clear, retry, move to top, remove), scan status (progress, last
  result, errors per source, stop), extension updates, category include/exclude.
- **Layout:** tabs on the Suwayomi page: Library, Scans, Sources (logos), Downloads, Categories.
- **Covers:** search box whose results show a small cover, title and source.

## Approaches
- Scans: (a) Suwayomi's `updateLibrary` mutation: takes categories only, cannot skip one source. (b) Manga Manager
  calls `fetchMangaAndChapters` per manga. **Picked (b)**: the only way to honour a switched-off source.
- State: (a) new tables with a migration, (b) the existing `tool_state` key/value table. **Picked (b)**.

## Constraints
- UI follows the owner's dark style guide, already in `ui/static/royal.css`: use its tokens, both themes.
- htmx, no build step, no new dependency, CSP-safe (no inline handlers, `htmx.config.allowEval = false`).
- Admin writes, viewers read. CSRF on every POST.
- Scanning is **off by default** (other installations must not have their Suwayomi changed by an upgrade).
  Switching it on stores Suwayomi's `globalUpdateInterval` and `autoDownloadNewChapters`, switching it off restores them.
- Approval is **on by default** (setting `pipeline.approve_new`).
- The repository is public: no series names from the owner's library.
