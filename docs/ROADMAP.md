# Roadmap (after 4.0.0)

Ideas that did not make 4.0.0, roughly in order of value.

1. **Metrics endpoint** (`/metrics`, Prometheus): last run duration, moved count, outbox depth, guard state, cache hit rate;
   plus a push URL for Uptime Kuma. The data is already in `runs` and the outbox.
2. **Audit log extensions**: an Audit page with filters and export; log alias edits, library changes, settings changes and
   logins (today: workflow step runs, trash actions, auto-resolve).
3. **API tokens** for automation instead of Basic auth with a user password: per-token scope (read / write), last used, revoke.
4. **Official-source discovery**: for each "No official yet" manga suggest Suwayomi titles that look like its official or
   uncensored version (title similarity), with a one-click alias.
5. **Suwayomi missing-chapter download** from the Missing tab: search / enqueue the missing chapters through the Suwayomi
   GraphQL API, and notify when a gap appears or closes.
6. **Signed cover links for ntfy**: short-lived signed URLs so notification covers load without exposing the dashboard
   login, replacing the public-cover assumption.
7. **Kavita library names on cards**: show the Kavita library name next to the library label on update and alias cards
   (data is already in the shared Kavita cache).
8. Smaller: per-series missing-chapter ignore ranges, cover refresh per series, saved CBZ bulk templates, dashboard charts
   (chapters per week, per-source reliability).
