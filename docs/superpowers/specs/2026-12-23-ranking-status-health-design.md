# 4.5.0: per-chapter ranking, MangaUpdates status, source health. 5.0.0: remove 3.x

## Why
Official and unofficial files of one chapter both landed in Kavita and were cleaned up by hand; Kavita shows almost every
series as ongoing; a broken source (Kagane) went unnoticed.

## Decisions (made by the owner)
- Chapter rank: official > group > unofficial, read from the scanlator prefix of the file name. Equal rank: the newest wins.
- Title rank (official / uncensored) is compared first; the chapter rank only breaks ties.
- Status in Kavita: MangaUpdates first, Suwayomi when there is no confident match.
- MangaUpdates matching: only exact title / alternative title; everything else is picked by hand on a page.
- Stale tab: explain only, change nothing.
- User-Agent: `MangaManager/<version> (+https://github.com/mbols2510/Manga-Manager)`.
- Remove the 3.x code and the 3.x importer. Deliver as two pull requests; the owner merges and releases.

## Approaches (status source)
1. MangaUpdates first, Suwayomi fallback (chosen): accurate, about 350 lookups, cached.
2. Suwayomi first, MangaUpdates for gaps: fewer calls, but "ongoing" is often out of date.

## Builder's calls
- Ranking follows `src.enabled`. Files whose names differ in a part / season / extra marker are never treated as the same
  chapter. The page-share check still applies.
- MangaUpdates: one request at a time, at least 1.5 s apart, honour `Retry-After` on 429/503, at most `mu.max_per_run`
  series per run; finished series are refreshed monthly, others weekly. Data is credited with a link.
- Kavita status is written through `/api/Series/metadata` and locked. A status the user locked by hand is left alone.
- Source health: from Suwayomi's last library update. A source is failing when at least `health.min_failed` manga and
  30 % of its checked manga failed, in two different updates. One ntfy message per outage, one on recovery.
- Unmatched series and picks live in `tool_state` (namespace `mu`); no migration.

## Non-goals
Source switching, ComicInfo metadata writing, age ratings, changing `src.min_page_pct`.
