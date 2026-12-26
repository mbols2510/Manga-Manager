# Official versions on Mangago and Comix - design

**Why:** Suwayomi's "Ignore re-uploaded chapters" (on) skips an official chapter whose number already exists. The
upgrade tool (`tools/upgrades.py`) covers this for MangaFire only. Kavita should get the official version by itself.
Seen on Mangago: an official chapter with the tag only in its name was skipped as a re-upload.

**Goals:** queue such chapters on MangaFire, Mangago and Comix; let the official file replace the other one in Kavita.
**Non-goals:** downloading already-missed chapters (user's choice: nothing); changing Suwayomi settings.
**Anti-goals:** mass downloads on first run; treating a chapter titled "An Official Debut" as official.

## Rules
- Official = scanlator holds "official" and not "unofficial" (as today; covers Comix `Official?`), OR the chapter
  name holds a bracket tag starting with that word: `[Official...]`. The word elsewhere in a name does not count.
- A chapter is queued when it is official, was not official in the snapshot, its number is above 0, and either the
  same chapter row was known before (flipped) or the same number has a non-official chapter (any scanlator,
  `Unknown` included). One rule for all watched sources.
- `upgrade.sources` default becomes `MangaFire*, Mangago*, Comix*`. No value is stored on this install.
- Unchanged: first sight of a manga only records it; grace days; max per run; busy manga skipped; preview.
- State key `un` now holds the numbers of all non-official chapters.
- My call: "same number" looks at the current list and the snapshot, so an official and a non-official chapter that
  appear between two checks are not missed. Queueing an already downloaded chapter does nothing.
- My call: on the first run after the update, every manga's chapters that are official under the new rule are recorded
  in `off` without queueing (state marked with a rule version). Covers chapters official only by name tag.
- `library_chapters` also returns the chapter name.
- `pipeline/preferred.chapter_rank`: a file name with the bracket tag ranks as official (2), unless unofficial.
  Suwayomi turns `:` into `_` in file names, so match the tag anywhere in the stem.

- My call: a new official row is not queued when its number already had an official chapter (state key `offn`), so
  an extension update cannot cause mass downloads. A corrected official re-upload is not fetched.

## Approaches
- One shared rule (picked): simple, fits the three sources.
- Per-source rules: more control, more settings to get wrong.
- Turning "Ignore re-uploaded chapters" off: rejected, an extension update can re-download everything.

## Risk
Mangago's unnumbered-source set runs ahead of the official one (by many chapters). We assume equal numbers are the same
story chapter; pages have not been compared. A replaced file goes to the trash and is restorable.
My call: the existing page-count guard stays (a newer file with under 50% of the pages keeps both, flagged).

## Done when
Tests cover: tag vs plain "official" in a name; Mangago-shaped entry queued; first sight queues nothing; old state
queues nothing on upgrade; file rank. Preview on the live library shows nothing to queue on first run.
