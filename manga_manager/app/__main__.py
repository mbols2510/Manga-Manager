"""python -m manga_manager.app  (or: python -m manga_manager serve-v4) -> uvicorn on 0.0.0.0:8080 (PORT overrides)."""
import os

import uvicorn


def serve() -> int:
    uvicorn.run("manga_manager.app.factory:create_app", factory=True, host="0.0.0.0",
                port=int(os.environ.get("PORT", "8080")))
    return 0


if __name__ == "__main__":
    raise SystemExit(serve())
