"""Manga Manager 4.x (FastAPI). The 3.x Flask modules next to this package are the legacy code being replaced."""
from .tools import models as _tool_models  # noqa: F401  (registers the tool tables on Base.metadata for Alembic checks)
