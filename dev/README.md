# Dev/test stack

Throwaway stack, compose project `mm4-dev`, named volumes only. It never mounts production folders
(`/home/bolm/docker/{kavita,suwayomi,postgresql,manga-manager/data,config}`).

| Service  | Host port (127.0.0.1) | Profile | Notes |
|----------|-----------------------|---------|-------|
| postgres | 25432                 | default | db `mm_test`, user `mm`, password `mm-test-only` |
| tests    | -                     | test    | python:3.12 container that runs pytest against `postgres` |
| kavita   | 25000                 | full    | **manual setup** |
| suwayomi | 24567                 | full    | **manual setup** |
| ntfy     | 28080                 | full    | no setup needed |

## Run the tests (only Postgres is needed)

    docker compose -f dev/compose.test.yml up -d postgres
    docker compose -f dev/compose.test.yml --profile test run --rm tests
    # one file:  PYTEST_ARGS="tests/v4 -k libraries" docker compose -f dev/compose.test.yml --profile test run --rm tests

From a host Python with the requirements installed:
`TEST_DATABASE_URL=postgresql://mm:mm-test-only@127.0.0.1:25432/mm_test python -m pytest`

The v4 tests create a throwaway Postgres schema per session, so they coexist with the 3.x tests
(which use the `public` schema of the same database). Kavita/Suwayomi are mocked in the unit tests.

## Samples

    python3 dev/make_samples.py     # writes dev/samples/{manga,novels} (git-ignored)

Copy them into the stack's named volumes if you want something to scan, e.g.
`docker cp dev/samples/manga/. mm4-dev-kavita-1:/manga/`.

## Setup of the `full` profile (automated)

    docker compose -f dev/compose.test.yml --profile full up -d kavita suwayomi ntfy
    python3 dev/make_samples.py
    python3 dev/setup_stack.py                      # Kavita admin + libraries + scan, Suwayomi library/categories, dev/.app.env
    docker compose -f dev/compose.test.yml --profile full up -d --build app    # the v4 app on http://127.0.0.1:28090

`setup_stack.py` registers the Kavita admin (`mmdev` / `Mmdev-test-1234`), creates the libraries Regular, Adult (manga,
`/manga/...`), Light novels and Fanfiction (books, `/books/...`) and writes `dev/.app.env` with the API key. Suwayomi's
*local source* is real: the sample series are copied into `Tachidesk/local`, added to its library and categorised through
GraphQL. Suwayomi cannot download from real sources, so downloads are emulated by copying CBZ files into
`/manga/_dl/mangas/Local source/<Series>/` (same volume as the Kavita libraries, so moves are renames).
The app logs in as `admin` / `admin-test-only`; set `paths.suwayomi_downloads=/manga/_dl/mangas` and approve the libraries
on the Libraries page (or `POST /api/libraries`), intake folders are `/books/_intake/{Novels,Fanfic}`.

Tear down: `docker compose -f dev/compose.test.yml --profile full --profile test down -v`.

## Intake (novels, fanfiction), digest, backup

- Give a library of type `novel` or `fanfic` an *Intake folder* (Libraries > edit). The `intake` job (every 60 s, silent when
  nothing is waiting) files `<intake>/<Series>/*.epub` into the library; for `fanfic` it also converts AO3 HTML saved by the
  AO3-track-reader userscript into a valid EPUB (metadata read from the HTML; originals go to `<intake>/.converted/`,
  unusable files to `<intake>/.failed/`). Files are written as `.part` and renamed, and only after they stopped changing
  for `settle_seconds`. Dry-run: Updates > Simulate next run.
- Notifications: `notify.digest` merges several due messages per channel into one; `notify.quiet_hours` (`22:00-07:00`, server
  time) holds delivery until the window ends.
- Settings > Backup (or `GET /api/backup/export`, `POST /api/backup/import?dry_run=true`) exports aliases, hidden titles,
  libraries and settings as JSON; secrets (ntfy token, Discord webhook) are never exported and never imported.
- Tests: pass the pytest args with `-e PYTEST_ARGS="tests/v4 -q"` to `docker compose run`.
