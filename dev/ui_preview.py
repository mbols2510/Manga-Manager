"""Serve the v4 UI with mocked Kavita/Suwayomi and seeded data, for looking at pages (no real services needed).

    docker compose -f dev/compose.test.yml --profile test run --rm -p 127.0.0.1:28090:8090 tests \
        sh -c "pip install -q -r requirements.txt && python dev/ui_preview.py"
Log in as admin / adminpw (or viewer / viewerpw). Uses its own schema `mm4_preview` in the test database."""
import os
import sys

import httpx
import uvicorn

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from manga_manager.app.cache import TTLCache  # noqa: E402
from manga_manager.app.clients.kavita import AsyncKavitaClient  # noqa: E402
from manga_manager.app.clients.suwayomi import AsyncSuwayomiClient  # noqa: E402
from manga_manager.app.config import BootstrapSettings  # noqa: E402
from manga_manager.app.factory import create_app  # noqa: E402
from manga_manager.app.models import Library, User  # noqa: E402
from manga_manager.app.security import hash_password  # noqa: E402

KAVITA = [{"id": 1, "name": "Regular", "type": 0, "folders": ["/preview/manga/Regular"]},
          {"id": 2, "name": "Light novels", "type": 4, "folders": ["/preview/books/Novels"]},
          {"id": 3, "name": "Archive", "type": 0, "folders": ["/preview/manga/Archive"]}]
CATS = [{"id": "1", "name": "Regular", "order": 1, "default": False, "mangas": {"totalCount": 42}},
        {"id": "2", "name": "Adult", "order": 2, "default": False, "mangas": {"totalCount": 7}},
        {"id": "3", "name": "Fanfiction", "order": 3, "default": False, "mangas": {"totalCount": 3}}]


def kavita_handler(request):
    if request.url.path == "/api/Plugin/authenticate":
        return httpx.Response(200, json={"token": "t"})
    return httpx.Response(200, json=KAVITA)


def suwayomi_handler(request):
    return httpx.Response(200, json={"data": {"categories": {"nodes": CATS}}})


def build():
    for d in ("manga/Regular", "manga/Archive", "books/Novels"):
        os.makedirs("/preview/" + d, exist_ok=True)
    cfg = BootstrapSettings(DATABASE_URL=os.environ["TEST_DATABASE_URL"], MM_DB_SCHEMA="mm4_preview",
                            KAVITA_URL="http://kavita.preview", KAVITA_API_KEY="k", SUWAYOMI_URL="http://suwayomi.preview",
                            ADMIN_USERNAME="admin", ADMIN_PASSWORD="adminpw")
    app = create_app(cfg,
                     kavita=AsyncKavitaClient(cfg.kavita_url, "k", cache=TTLCache(60), transport=httpx.MockTransport(kavita_handler)),
                     suwayomi=AsyncSuwayomiClient(cfg.suwayomi_url, cache=TTLCache(60), transport=httpx.MockTransport(suwayomi_handler)))
    return app


if __name__ == "__main__":
    app = build()
    @app.on_event("startup")
    async def seed():
        async with app.state.sessionmaker() as s, s.begin():
            from sqlalchemy import select
            if not (await s.execute(select(Library))).first():
                s.add(User(username="viewer", password_hash=hash_password("viewerpw"), role="viewer"))
                s.add(Library(name="Regular", category_rule="Regular*", kavita_library_id=1, path="/preview/manga/Regular",
                              type="manga", notify_topic="manga"))
                s.add(Library(name="Light novels", category_rule="Novels", kavita_library_id=2, path="/preview/books/Novels",
                              type="novel"))
                s.add(Library(name="Old archive", category_rule="Archive", path="/preview/missing", type="manga", enabled=False))

    uvicorn.run(app, host="0.0.0.0", port=8090)
