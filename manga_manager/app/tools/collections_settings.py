"""Settings of the CBZ editor, Collections and Combine tools, registered into the shared typed store."""
from __future__ import annotations

from ..settings_store import DEFAULTS

DEFAULTS_ADDED = {
    "cbz.max_upload_mb": (2048, int),
    "col.enabled": (True, bool),
    "col.interval_hours": (24, int),
    "col.library_ids": ([], list),     # ids from the libraries table; empty = every Kavita series
    "col.first_match_only": (False, bool),
    "col.topic": ("kavita-collections", str),
}

GROUPS = [
    ("CBZ editor and collections", [
        ("cbz.max_upload_mb", "CBZ editor: largest upload (MB)", "Larger uploads are refused."),
        ("col.enabled", "Collections: run on a schedule", "Run now always works."),
        ("col.interval_hours", "Collections: hours between runs", ""),
        ("col.library_ids", "Collections: library ids",
         "Ids from the Libraries page, comma separated. Empty looks at every Kavita series."),
        ("col.first_match_only", "Collections: first matching rule only", "A series joins only the first rule that matches it."),
        ("col.topic", "Collections: ntfy topic", ""),
    ]),
]


def register() -> None:
    """Idempotent; called when the app is built."""
    DEFAULTS.update(DEFAULTS_ADDED)
    from ..ui import settings_page
    have = {title for title, _ in settings_page.GROUPS}
    for title, fields in GROUPS:
        if title not in have:
            settings_page.GROUPS.append((title, fields))
