"""Library mapping validation (filesystem checks)."""
from __future__ import annotations

import os
from pathlib import Path


def check_library_path(path: str) -> list[str]:
    """Problems with a library folder (empty list = fine)."""
    problems = []
    if not path or not os.path.isabs(path):
        return ["path must be absolute"]
    p = Path(path)
    if not p.exists():
        return [f"path does not exist: {path}"]
    if not p.is_dir():
        return [f"path is not a directory: {path}"]
    if not os.access(p, os.W_OK | os.X_OK):
        problems.append(f"path is not writable: {path}")
    return problems
