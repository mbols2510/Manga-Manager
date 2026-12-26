# Official chapters on Mangago and Comix - plan

> REQUIRED SUB-SKILL: superpowers:executing-plans (native execution, user chose "approve and build").

**Spec:** ../specs/2026-12-27-official-chapters-design.md
**Tech:** Python 3.12, pytest (dev/compose.test.yml).
**Constraints:** first run after update queues nothing; no new settings; no migration.
**Review focus:** "An Official Debut" is not official; `Official?` is; `unofficial` never is; upgraded state queues nothing.

### Task 1: rules in tools/upgrades.py
Files: tools/upgrades.py, clients/suwayomi.py (CHAPTERS_QUERY and library_chapters gain `name`), tools/settings.py
(default `["MangaFire*", "Mangago*", "Comix*"]`, help text). Test: tests/v4/tools/test_official_sources.py.
Produces: `is_official(scanlator, name="") -> bool`; state entries gain `"rules": 2`.
- [ ] failing tests: tag vs plain word; Mangago-shaped entry queued; same-run pair queued; first sight nothing;
      state without `rules` queues nothing for name-tagged chapters and keeps genuine flips
- [ ] implement, pass, commit

### Task 2: file rank in pipeline/preferred.py
`chapter_rank(name)` returns 2 for `[Official...` anywhere in the stem unless unofficial. Test in test_chapter_rank.py.
- [ ] failing test, implement, pass, commit
