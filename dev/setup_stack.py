"""Automate the manual setup of the `full` dev profile (stdlib only, idempotent).

    docker compose -f dev/compose.test.yml --profile full up -d kavita suwayomi ntfy
    python3 dev/make_samples.py
    python3 dev/setup_stack.py

* Kavita: registers the admin on first run (POST /api/Account/register), logs in, creates the libraries pointing at
  the sample folders inside the `samples-manga` / `samples-books` volumes, scans them, writes dev/.app.env
  (KAVITA_API_KEY) for the `app` service.
* Suwayomi: its *local source* is real. The sample series are copied into Tachidesk/local, added to the library
  through GraphQL and put in categories (Regular, Adult). Suwayomi cannot download from real sources here, so
  "downloads" are emulated by dropping CBZ files into /manga/_dl/mangas/Local source/<Series>/ (see dev/README.md).

Only containers/volumes of the mm4-dev project are touched.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from make_samples import make_cbz, make_epub, png  # noqa: E402

KAVITA = "http://127.0.0.1:25000"
SUWAYOMI = "http://127.0.0.1:24567"
KAVITA_C, SUWAYOMI_C = "mm4-dev-kavita-1", "mm4-dev-suwayomi-1"
USER, PASSWORD, EMAIL = "mmdev", "Mmdev-test-1234", "mmdev@example.invalid"
HERE = Path(__file__).parent


def http(method: str, url: str, body=None, token: str | None = None, raw: bool = False):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            out = r.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"{method} {url}: HTTP {exc.code} {exc.read()[:300]!r}") from None
    if raw:
        return out
    return json.loads(out) if out.strip()[:1] in (b"{", b"[", b'"') else out.decode()


def wait(url: str, what: str, tries: int = 90) -> None:
    for _ in range(tries):
        try:
            urllib.request.urlopen(url, timeout=3).read()
            return
        except Exception:  # noqa: BLE001
            time.sleep(2)
    raise SystemExit(f"{what} did not come up at {url}")


def docker(*args: str) -> None:
    subprocess.run(["docker", *args], check=True)


# ------------------------------------------------------------------ sample trees
def stage(tmp: Path) -> None:
    for series, nums in (("Sample Series A", (1, 2, 3)), ("Sample Series B", (1, 2, 3))):
        for n in nums:
            make_cbz(tmp / "manga/Regular" / series / f"{series} - Chapter {n:03d}.cbz", series, str(n))
            make_cbz(tmp / "suwa" / series / f"Chapter {n:03d}.cbz", series, str(n))
    make_cbz(tmp / "manga/Adult/Sample Adult/Sample Adult - Chapter 001.cbz", "Sample Adult", "1")
    make_cbz(tmp / "suwa/Sample Adult/Chapter 001.cbz", "Sample Adult", "1")
    for n in (1, 2):                      # a series Kavita does not have yet (the pipeline creates it)
        make_cbz(tmp / "suwa/Fresh Series" / f"Chapter {n:03d}.cbz", "Fresh Series", str(n))
    for folder in ("suwa/Sample Series A", "suwa/Sample Series B", "suwa/Sample Adult", "suwa/Fresh Series"):
        (tmp / folder).mkdir(parents=True, exist_ok=True)
        (tmp / folder / "cover.png").write_bytes(png((200, 40, 40), 64, 96))
    for title in ("Sample Novel Vol 1", "Sample Novel Vol 2"):
        make_epub(tmp / "books/Novels/Sample Novel" / f"{title}.epub", title)
    for d in ("manga/_dl/mangas/Local source", "books/_intake/Novels", "books/_intake/Fanfic", "books/Fanfic"):
        (tmp / d).mkdir(parents=True, exist_ok=True)


def seed_files() -> None:
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        stage(tmp)
        docker("cp", f"{tmp}/manga/.", f"{KAVITA_C}:/manga/")
        docker("cp", f"{tmp}/books/.", f"{KAVITA_C}:/books/")
        docker("exec", KAVITA_C, "chown", "-R", "1000:1000", "/manga", "/books")   # the app runs as uid 1000
        docker("exec", SUWAYOMI_C, "mkdir", "-p", "/home/suwayomi/.local/share/Tachidesk/local")
        docker("cp", f"{tmp}/suwa/.", f"{SUWAYOMI_C}:/home/suwayomi/.local/share/Tachidesk/local/")


# ------------------------------------------------------------------ Kavita
def kavita_setup() -> str:
    wait(f"{KAVITA}/api/health", "Kavita")
    try:
        user = http("POST", f"{KAVITA}/api/Account/register",
                    {"username": USER, "email": EMAIL, "password": PASSWORD})
        print("kavita: admin registered")
    except RuntimeError:
        user = http("POST", f"{KAVITA}/api/Account/login", {"username": USER, "password": PASSWORD})
        print("kavita: admin already exists, logged in")
    token, api_key = user["token"], user["apiKey"]
    existing = {l["name"]: l for l in http("GET", f"{KAVITA}/api/Library/libraries", token=token)}
    wanted = [("Regular", 0, "/manga/Regular"), ("Adult", 0, "/manga/Adult"),
              ("Light novels", 2, "/books/Novels"), ("Fanfiction", 2, "/books/Fanfic")]
    for name, typ, folder in wanted:
        if name in existing:
            continue
        http("POST", f"{KAVITA}/api/Library/create", {
            "name": name, "type": typ, "folders": [folder], "folderWatching": False, "includeInDashboard": True,
            "includeInSearch": True, "manageCollections": True, "manageReadingLists": True, "allowScrobbling": False,
            "allowMetadataMatching": True, "enableMetadata": True, "removePrefixForSortName": False,
            "inheritWebLinksFromFirstChapter": False, "defaultLanguage": "", "fileGroupTypes": [1] if typ == 0 else [2],
            "excludePatterns": [], "metadataProvider": 3}, token=token)
        print(f"kavita: library {name} created")
    http("POST", f"{KAVITA}/api/Library/scan-all", token=token)
    return api_key


# ------------------------------------------------------------------ Suwayomi
def gql(query: str, variables: dict | None = None) -> dict:
    out = http("POST", f"{SUWAYOMI}/api/graphql", {"query": query, "variables": variables or {}})
    if out.get("errors"):
        raise RuntimeError(f"graphql: {out['errors']}")
    return out["data"]


def suwayomi_setup() -> None:
    wait(f"{SUWAYOMI}/api/v1/settings/about", "Suwayomi")
    nodes = gql('mutation { fetchSourceManga(input: {source: "0", type: POPULAR, page: 1}) { mangas { id title } } }')
    mangas = {m["title"]: int(m["id"]) for m in nodes["fetchSourceManga"]["mangas"]}
    print("suwayomi: local source mangas", mangas)
    cats = {c["name"]: int(c["id"]) for c in gql("{ categories { nodes { id name } } }")["categories"]["nodes"]}
    for name in ("Regular", "Adult"):
        if name not in cats:
            cats[name] = int(gql("mutation($n: String!) { createCategory(input: {name: $n}) { category { id } } }",
                                 {"n": name})["createCategory"]["category"]["id"])
    plan = {"Sample Series A": "Regular", "Sample Series B": "Regular", "Fresh Series": "Regular",
            "Sample Adult": "Adult"}
    for title, cat in plan.items():
        mid = mangas.get(title)
        if mid is None:
            print(f"suwayomi: {title} not found in local source")
            continue
        gql("mutation($id: Int!) { updateManga(input: {id: $id, patch: {inLibrary: true}}) { manga { id } } }",
            {"id": mid})
        gql("mutation($id: Int!, $c: [Int!]!) { updateMangaCategories(input: {id: $id, patch: {addToCategories: $c}}) "
            "{ manga { id } } }", {"id": mid, "c": [cats[cat]]})
    print("suwayomi: library:", gql("{ mangas(condition: {inLibrary: true}) { nodes { id title "
                                    "categories { nodes { name } } } } }")["mangas"]["nodes"])


def main() -> int:
    seed_files()
    api_key = kavita_setup()
    suwayomi_setup()
    (HERE / ".app.env").write_text(f"KAVITA_API_KEY={api_key}\n")
    print("wrote dev/.app.env; start the app with:  docker compose -f dev/compose.test.yml --profile full up -d app")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
