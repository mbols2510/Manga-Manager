"""Decorative frames around the covers of mature categories on the Updates page (ported from 3.x, #7 / #13).

The image handling (frame folders, built-in frame, cover window) is the 3.x FrameStore, unchanged, so a
`config/frames` folder made for 3.x keeps working: frames/adult/*.png, frames/hentai/*.png, frames/mature/*.png.
A frame is picked at random for every cover each time the page (or the next batch of cards) is drawn."""
from __future__ import annotations

import logging
import os
import random
from pathlib import Path

from fastapi import Request

from ...frames import FrameStore, slug

log = logging.getLogger(__name__)


def frames_dir(request_or_app) -> Path:
    app = getattr(request_or_app, "app", request_or_app)
    configured = app.state.settings.frames_dir
    if configured:
        return Path(configured)
    return Path(os.environ.get("MANGA_MANAGER_CONFIG", "/config/config.yml")).parent / "frames"


def store_for(app, categories: list[str]) -> FrameStore:
    return FrameStore(frames_dir(app), list(categories))


def install_defaults(app, categories: list[str]) -> None:
    """First start: put the built-in frame and the guide image where they can be replaced (never overwrites)."""
    try:
        store_for(app, categories).install_defaults()
    except Exception as exc:  # noqa: BLE001 - frames are decoration, never a reason not to start
        log.warning("cover frames: %s", exc)


class FrameChooser:
    """Per request: the usable frames of each category (read once), and a random pick per card."""

    def __init__(self, request: Request, categories: list[str]):
        self.store = store_for(request.app, categories)
        self._options: dict[str, list[dict]] = {}

    def options(self, category: str) -> list[dict]:
        key = category.casefold()
        if key not in self._options:
            out = []
            for i, f in enumerate(self.store.frames_for(category)):
                try:
                    mtime = int(f.path.stat().st_mtime)
                except OSError:
                    continue
                out.append({**f.css(), "url": f"/frame/{slug(category)}/{i}?v={mtime}", "span": f.columns})
            self._options[key] = out
        return self._options[key]

    def pick(self, category: str) -> dict | None:
        options = self.options(category)
        return random.choice(options) if options else None
