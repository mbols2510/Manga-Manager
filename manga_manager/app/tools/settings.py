"""Settings of the tool tabs. They live in the shared DB-backed store, so they are registered into its typed
DEFAULTS (unknown keys are rejected) and shown as their own groups on the Settings page."""
from __future__ import annotations

from ..settings_store import DEFAULTS

TOOL_DEFAULTS = {
    # Doubles
    "dc.scan_interval_minutes": (15, int),
    "dc.library_ids": ([], list),            # Kavita library ids; empty = every manga library of the libraries table
    "dc.require_different_size": (False, bool),
    "dc.trash_retention_days": (7, int),     # 0 keeps trashed files until purged by hand
    "dc.auto_resolve": (False, bool),        # settle doubles at move time (official, else newest) with the safety checks
    "dc.notify_enabled": (True, bool),
    "dc.topic": ("Double_Chapters", str),
    "dc.notify_weekday": (0, int),           # 0 = Monday
    "dc.notify_hour": (9, int),
    "dc.notify_always": (True, bool),
    # Missing chapters
    "miss.enabled": (True, bool),
    "miss.interval_hours": (6, int),
    "miss.library_ids": ([], list),
    "miss.notify_enabled": (True, bool),
    "miss.topic": ("", str),                 # empty = the doubles digest topic
    "miss.notify_weekday": (0, int),
    "miss.notify_hour": (10, int),
    "miss.notify_always": (False, bool),
    # Stale manga
    "stale.enabled": (True, bool),
    "stale.interval_hours": (24, int),
    "stale.months": (6, int),
    "stale.categories": (["REGULAR", "ADULT"], list),   # Suwayomi category names; case-insensitive, globs allowed
    # MangaUpdates
    "mu.enabled": (True, bool),
    "mu.interval_hours": (1, int),
    "mu.max_per_run": (100, int),
    "status.sync": (True, bool),
    # Source health
    "health.enabled": (True, bool),
    "health.min_failed": (3, int),
    "health.topic": ("", str),               # empty = the doubles digest topic
    # Deprecated sources
    "depr.notify_enabled": (True, bool),
    "depr.topic": ("", str),                 # empty = the doubles digest topic
    "depr.notify_weekday": (0, int),
    "depr.notify_hour": (9, int),
    # Official upgrades
    "upgrade.enabled": (True, bool),
    "upgrade.interval_hours": (6, int),
    "upgrade.sources": (["MangaFire*", "Mangago*", "Comix*"], list),    # Suwayomi source names (globs); other sources are never touched
    "upgrade.grace_days": (7, int),
    "upgrade.max_per_run": (10, int),
    # Thumbnail cleanup
    "thumbs.enabled": (True, bool),
    "thumbs.every_days": (7, int),
    "thumbs.scope": ("database", str),            # "database": id unknown to Suwayomi; "library": id not in the library
    "thumbs.keep_days": (14, int),
    "thumbs.max_percent": (50, int),
    # Media issues
    "media.auto_fix": (True, bool),
    "media.notify": (True, bool),
    "media.topic": ("Media_Issues", str),
    # Scheduled backup
    "backup.enabled": (True, bool),
    "backup.hour": (3, int),
    "backup.every_days": (1, int),
    "backup.keep": (14, int),
    "backup.dir": ("/backups", str),
}

GROUPS = [
    ("Doubles", [
        ("dc.scan_interval_minutes", "Look for doubles every (minutes)", "Kavita chapters that have more than one file."),
        ("dc.library_ids", "Kavita library ids to check", "Comma separated. Empty checks every manga library you mapped."),
        ("dc.require_different_size", "Only flag files of different sizes", ""),
        ("dc.auto_resolve", "Settle doubles when a chapter is moved",
         "Keeps the official file, else the newest. Anything that fails a safety check is left for you."),
        ("dc.trash_retention_days", "Delete trashed files after (days)", "0 keeps them until you empty the trash."),
        ("dc.notify_enabled", "Send the weekly doubles digest", "Needs the ntfy server URL under Notifications."),
        ("dc.topic", "Digest ntfy topic", ""),
        ("dc.notify_weekday", "Digest weekday (0 = Monday)", ""),
        ("dc.notify_hour", "Digest hour (0-23)", "Container time zone."),
        ("dc.notify_always", "Also send the digest when nothing is found", ""),
    ]),
    ("Missing chapters", [
        ("miss.enabled", "Check on a schedule", "Check now always works."),
        ("miss.interval_hours", "Check every (hours)", ""),
        ("miss.library_ids", "Kavita library ids to check", "Comma separated. Empty checks every manga library you mapped."),
        ("miss.notify_enabled", "Send the weekly missing-chapters digest", "Needs the ntfy server URL under Notifications."),
        ("miss.topic", "Digest ntfy topic", "Empty uses the doubles digest topic."),
        ("miss.notify_weekday", "Digest weekday (0 = Monday)", ""),
        ("miss.notify_hour", "Digest hour (0-23)", "Container time zone."),
        ("miss.notify_always", "Also send the digest when nothing is missing", ""),
    ]),
    ("Stale manga", [
        ("stale.enabled", "Check on a schedule", "Check now always works."),
        ("stale.interval_hours", "Check every (hours)", ""),
        ("stale.months", "No update for (months)", "Listed when no chapter, from any source, was uploaded for this long."),
        ("stale.categories", "Suwayomi categories to watch", "Comma separated, not case sensitive; * matches anything. A manga counts once, whichever sources carry it."),
    ]),
    ("MangaUpdates", [
        ("mu.enabled", "Look manga up on MangaUpdates", "Sends the title to api.mangaupdates.com, slowly and cached. Off: only Suwayomi's status is used."),
        ("mu.interval_hours", "Run every (hours)", ""),
        ("mu.max_per_run", "Most lookups per run", "About two requests each, at least 1.5 seconds apart."),
        ("status.sync", "Write the publication status to Kavita", "Sets and locks Ongoing, Hiatus, Completed, Cancelled or Ended. A status you locked in Kavita yourself is left alone."),
    ]),
    ("Source health", [
        ("health.enabled", "Warn when a source keeps failing", "Read from Suwayomi's library update; one ntfy message per outage, one when it works again."),
        ("health.min_failed", "Failed manga before it counts", "And at least 30 % of that source's manga, in two updates in a row."),
        ("health.topic", "ntfy topic", "Empty uses the doubles digest topic."),
    ]),
    ("Deprecated sources", [
        ("depr.notify_enabled", "Send the weekly deprecated-source report", "Only when something is deprecated. Needs the ntfy server URL under Notifications."),
        ("depr.topic", "Report ntfy topic", "Empty uses the doubles digest topic."),
        ("depr.notify_weekday", "Report weekday (0 = Monday)", ""),
        ("depr.notify_hour", "Report hour (0-23)", "Container time zone."),
    ]),
    ("Official upgrades", [
        ("upgrade.enabled", "Queue official versions on a schedule", "Turn 'Ignore re-uploaded chapters' ON in Suwayomi; this downloads only chapters that became official afterwards. Preview always works."),
        ("upgrade.interval_hours", "Check every (hours)", ""),
        ("upgrade.sources", "Suwayomi sources to watch", "Comma separated source names, not case sensitive; * matches anything, e.g. MangaFire*. Official means the scanlator says so or the chapter name has an [Official ...] tag. Other sources are never touched."),
        ("upgrade.grace_days", "Newly added series wait (days)", "A series added to the Suwayomi library less than this long ago is only recorded, so it never downloads twice while its first download is running."),
        ("upgrade.max_per_run", "Most chapters queued per run", "The rest wait for the next run."),
    ]),
    ("Thumbnail cleanup", [
        ("thumbs.enabled", "Clean up on a schedule", "Moves cover files whose manga id Suwayomi no longer has to the thumbnail trash. Preview always works."),
        ("thumbs.every_days", "Clean up every (days)", ""),
        ("thumbs.scope", "Orphan means", "database = the id is unknown to Suwayomi (safe); library = the manga is no longer in the library."),
        ("thumbs.keep_days", "Delete trashed thumbnails after (days)", "0 keeps them until you remove them by hand."),
        ("thumbs.max_percent", "Refuse above (% of the files)", "A run that would remove more than this share of the covers is refused."),
    ]),
    ("Media issues", [
        ("media.auto_fix", "Repair Kavita's Media Issues after a move",
         "After a run, CBZ and EPUB files it just moved that Kavita lists under Media Issues are repaired (CBZ pages re-saved as PNG, EPUB files fixed where needed; the original goes to the trash). "
         "Each file is tried once. Fix now on the Media Issues tab always works."),
        ("media.notify", "Send an ntfy message when a repair fails", "Needs the ntfy server URL under Notifications."),
        ("media.topic", "ntfy topic", ""),
    ]),
    ("Scheduled backup", [
        ("backup.enabled", "Back up on a schedule", "Writes the same JSON file as Download backup."),
        ("backup.hour", "Backup hour (0-23)", "Container time zone."),
        ("backup.every_days", "Back up every (days)", ""),
        ("backup.keep", "Keep this many backups", "Once there are more, the oldest are deleted."),
        ("backup.dir", "Backup folder", "A path inside the container, for example /backups (mount a folder there)."),
    ]),
]


DEFAULTS.update(TOOL_DEFAULTS)     # at import, so any code touching a tool setting finds it registered


def register() -> None:
    """Show the tool settings as groups on the Settings page. Idempotent; called when the app is built."""
    from ..ui import settings_page
    have = {title for title, _ in settings_page.GROUPS}
    for title, fields in GROUPS:
        if title not in have:
            settings_page.GROUPS.append((title, fields))


def int_ids(raw) -> list[int]:
    """Library id list as stored (ints, or digit strings from the settings form)."""
    return [int(str(x).strip()) for x in (raw or []) if str(x).strip().isdigit()]
