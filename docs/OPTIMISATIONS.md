# Optimisations

Numbers refer to the list in `docs/functions-and-workflows.md` section 13 (written against 3.6.3).

## Delivered in 4.0.0

| # | Item | How |
|---|---|---|
| 1 | Folder activity scan on large NAS libraries | cheap `scandir` + mtime scan of ready folders before any API call |
| 2 | Repeated full `all_series` fetches | one shared short-TTL cache (`SERIES_CACHE_TTL`, `cache.series_ttl_seconds`) used by every client and tab |
| 6 | Blocking scan waits hold the run lock | scan, progress carry and covers run in a deferred follow-up job; the lock is released after the moves |
| 7 | Idle runs rebuilt both indexes | idle fast-path: nothing ready, no API calls |
| 9 | Non-atomic moves | temp name then `replace`; trash keeps replaced files restorable |
| 11 | Read progress lost on a crash | carries are persisted in the database |
| 13 | One offline connection paused everything | per-job requirements |
| 14 | No notification retry | outbox table with backoff, digest mode, quiet hours |
| - | Undo / simulate / backup | undo last move, simulate next run, JSON backup of aliases, libraries and settings |

## Suggested, not done

- 3, 8: incremental Missing / Collections / Doubles checks driven by Kavita's last-change timestamps instead of one call per series.
- 4: remember "no Suwayomi counterpart" for covers until the Suwayomi library changes.
- 5: cache page counts of archives.
- 10, 12: verified write-then-swap for series-name alignment; resumable bulk Doubles batches.
- Metrics endpoint and API tokens (see ROADMAP.md).
- Not measured: none of the above was benchmarked against a production-size library.
