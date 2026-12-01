# Missing chapters tab (issue #16) — design (approved)

**Why:** see at a glance which Kavita manga series have gaps in their chapter numbers.

**Goals:** new "Missing" tab listing series + missing chapters; badge/link on Updates dashboard; ignore per series.
**Non-goals:** notifications, downloading missing chapters, per-gap ignore, volume-only series.

**Approach (only sensible one):** new tool `tools/missing_chapters.py` like Collections. Background job (default 6h,
"Check now" button) scans Kavita and caches result in DB kv ns `miss`; page reads the cache. Live check per page load rejected: one Kavita call per series is too slow.

**Rules (my calls):** libraries = Kavita type Manga (setting overrides); gap = whole numbers between lowest and highest
existing chapter that are absent; decimals (20.1) ignored; volume-only (-100000/special) skipped; a ranged file covers its range.
Ignored series stored in kv, undo via "Ignored" view. Release 3.4.0.
