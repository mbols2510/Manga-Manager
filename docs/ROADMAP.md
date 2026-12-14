# Roadmap (after 4.0.0)

Ideas that did not make 4.0.0, roughly in order of value. (Signed cover links for ntfy, which an earlier version of this
list contained, shipped in 4.0.0.)

1. **User management and API tokens**: a page to add viewers/admins and change passwords (today accounts come from the bootstrap
   admin or the 3.x import, and a new one means a hand-written `INSERT`), and per-token scope (read / write), last used and revoke for
   automation instead of Basic auth with a user password.
2. **Metrics endpoint** (`/metrics`, Prometheus): last run duration, moved count, outbox depth, guard state, cache hit rate;
   plus a push URL for Uptime Kuma. The data is already in `runs` and the outbox.
3. **Audit log extensions**: an Audit page with filters and export; log alias edits, library changes, settings changes and
   logins (today: Workflow step runs and edits, trash actions, auto-resolve).
4. **Incremental checks**: Missing, Collections and Doubles only look at series that changed (Kavita's last-change timestamps, or
   the series the pipeline just touched) with a daily full pass; cache archive page counts; remember series without a Suwayomi
   counterpart for the cover pass.
5. **Official-source discovery**: for each "No official yet" manga suggest Suwayomi titles that look like its official or
   uncensored version (title similarity), with a one-click alias.
6. **Suwayomi missing-chapter download** from the Missing tab: search / enqueue the missing chapters through the Suwayomi
   GraphQL API, and notify when a gap appears or closes.
7. **Kavita library names on cards**: show the Kavita library name next to the library label on update and alias cards
   (data is already in the shared Kavita cache).
8. **Resumable bulk Doubles batches** (plan and progress persisted).
9. Smaller: per-series missing-chapter ignore ranges, cover refresh per series, saved CBZ bulk templates, dashboard charts
   (chapters per week, per-source reliability, Kavita wait per run).
