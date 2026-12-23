# Optimisations

Numbers refer to the list in section 13 of the 4.0.0 `docs/functions-and-workflows.md` (the analysis was written against 3.6.3; section 13
carries the status of every item).

## Delivered in 4.0.0

| # | Item | How |
|---|---|---|
| 1 | Folder activity scan on large NAS libraries | one `scandir` of the download root and of each manga folder, cached by directory mtime; remembered skips are not re-read until a change or `pipeline.skip_recheck_seconds` |
| 2 | Repeated full `all_series` fetches | one shared short-TTL cache (`SERIES_CACHE_TTL`, `cache.series_ttl_seconds`, default 60 s) used by both clients and every tab |
| 6 | Blocking scan waits hold the run lock | scan waiting, read-progress carry, new-series linking and covers run in the deferred `pipeline-followup` job; the run lock is released after the moves |
| 7 | Idle runs rebuilt both indexes | idle fast path: nothing ready, no Suwayomi or Kavita call; `outbox`, `intake` and `pipeline-followup` are idle checks against the database too |
| 9, 10 | Non-atomic moves, risky series-name rewrite | temp name then `os.replace`; the series-name rewrite happens in the same pass, is verified (central directory, sizes, rewritten entry CRC) and swapped in; the source is removed last; replaced files stay restorable in the trash |
| 11 | Read progress lost on a crash | carries are persisted in the `carries` table |
| 13 | One offline connection paused everything | per-job connection requirements (moving needs Suwayomi, Kavita and the folders; the outbox needs none) |
| 14 | No notification retry | `outbox` table with backoff (8 attempts), digest mode, quiet hours, Retry failed |
| 16 | No audit of command steps | `audit_log` for every Workflow step run, edit and reset, plus trash and Doubles actions |
| 20, 21, 22, 24, 29 | Digest/quiet hours, undo/re-run, auto-resolve doubles, richer collections, backup and simulate | delivered as features (see CHANGELOG) |
| - | Moves over a network share | one streaming pass for copy + series rename, `pipeline.move_workers` parallel chapters, run timings, mount-layout warning (`dev/bench_move.py`: 85 synthetic 15 MB chapters 50 s -> 7 s on a local disk) |
| - | Alias suggestions blocking the event loop | threaded ranking over a cached index (100 aliases x 5000 series: about 19 s -> 0.3 s cold), plus an event-loop watchdog |
| - | Slow tool pages | stale-while-revalidate Kavita data (1.5 s cap), lazy covers, at most 4 Kavita cover requests at once, `Server-Timing` and slow-request logging |
| - | CI and image build | arm64 image built without QEMU, tests parallel with pytest-xdist (about 60 s), a tested release commit is not tested twice |

## Not done (open)

- 3, 8: incremental Missing / Collections / Doubles checks driven by Kavita's last-change timestamps, or by the series the
  pipeline just touched, instead of one call per series.
- 4: remember "no Suwayomi counterpart" for covers until the Suwayomi library changes (today the follow-up pass re-matches
  every unlocked series and only logs the count).
- 5: cache page counts of archives (`preferred.count_pages` opens the archives of every conflicting chapter).
- 12: a resumable bulk Doubles batch.
- 17-19, 23, 25-28: dashboard widgets, Suwayomi actions from Missing, official-source discovery, metrics, API tokens, per-series cover
  refresh, saved CBZ bulk templates (see ROADMAP.md).

Measurements quoted above come from synthetic data (`dev/bench_move.py`, test fixtures); none of the open items, and none of the
delivered ones except as stated, was benchmarked against a production-size library.
