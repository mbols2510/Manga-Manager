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
