# Covers page: cover links and monthly refresh - design

**Why:** manga-manager sets a Kavita cover once (`pipeline/followup.fix_covers`) and never refreshes it. Title
matching can pick the wrong Suwayomi entry (official vs normal, combined series).

**Goals:** refresh Kavita covers monthly; see, change and unhook the Kavita-series to Suwayomi-manga link per series.
**Non-goals:** changing aliases or chapter filing (links affect covers only, user's choice); novels and fanfiction.
**Anti-goals:** overwriting a cover on a series manga-manager never set, unless the user switched it on.

## Rules
- Series listed: those in enabled `manga` libraries.
- Link per series, one of: automatic (default), a chosen library manga, unhooked.
- Automatic = all candidates (every alias pointing at the series, plus title matches), preferring a normal one, even
  over an alias to the official entry. My call: an entry is official when its title or alias has an
  Official/Uncensored rank, or it is in the `pipeline.official_library` category. Only if none is normal is an
  official one used.
- Monthly on/off per series. Default on only for series recorded in `cover_uploads` (30 today); others off.
- Unhooked: no cover is set by any job, including the existing first-time step and the cover file. A chosen manga
  is used by those too.
- Monthly run: for each switched-on, linked series upload the Suwayomi cover (locked, as `covers.lock` says) when
  the linked manga or its thumbnail changed since the last upload. Failures are listed and do not stop the run.
- "Update now" on the page: same, all switched-on series; per series "Set now" uploads even if unchanged.
- "Unchanged" needs the last manga id and image mtime: both already in `cover_uploads`.
- Settings > Covers: `covers.monthly` (on). `covers.enabled` off stops everything.
- Schedule: every 30 days, last run stored so restarts do not reset it.
- My call: the first scheduled run is 30 days after install, so links can be checked first.
- A cover changed by hand on a switched-on series is overwritten only when the Suwayomi image or the link changes,
  or on "Set now". Unhook or switch off to keep it for good.

## Page (Tools > Covers)
Row: series name, current Kavita cover, linked Suwayomi cover, link picker (search library manga), monthly
checkbox, Unhook / Automatic, Set now. Filter box; "only switched on" and "unmatched" filters. Admin only, CSRF as
the other tool pages.

## Approaches
- Own link store (picked): `tool_state` namespace `covers`, no migration.
- Reuse aliases: less code, but unhooking would change chapter filing.

## Done when
Tests cover: normal preferred over official; unhooked skipped everywhere; default on/off; unchanged skipped;
failure reported; monthly due logic; page actions. Checked in a browser against the dev preview.
