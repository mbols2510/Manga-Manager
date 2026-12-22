# Dev/test stack (Manga Manager 4.0.0)

Throwaway stack, compose project `mm4-dev`, named volumes only. It never mounts production folders
(`/home/bolm/docker/{kavita,suwayomi,postgresql,manga-manager/data,config}`).

| Service  | Host port (127.0.0.1) | Profile | Notes |
|----------|-----------------------|---------|-------|
| postgres | 25432                 | default | db `mm_test`, user `mm`, password `mm-test-only` |
| tests    | -                     | test    | python:3.12 container that runs pytest against `postgres` |
| kavita   | 25000                 | full    | set up by `dev/setup_stack.py` |
| suwayomi | 24567                 | full    | set up by `dev/setup_stack.py` |
| ntfy     | 28080                 | full    | no setup needed |
| app      | 28090                 | full    | the 4.x app built from this checkout (`admin` / `admin-test-only`) |

## Run the tests (only Postgres is needed)

    docker compose -f dev/compose.test.yml up -d postgres
    docker compose -f dev/compose.test.yml --profile test run --rm tests
    # one file:  PYTEST_ARGS="tests/v4 -k libraries" docker compose -f dev/compose.test.yml --profile test run --rm tests
    # parallel:  PYTEST_ARGS="-n auto --dist loadfile" docker compose -f dev/compose.test.yml --profile test run --rm tests

From a host Python with the requirements installed:
`TEST_DATABASE_URL=postgresql://mm:mm-test-only@127.0.0.1:25432/mm_test python -m pytest`

`tests/v4/` (the 4.x suite) creates a throwaway Postgres schema per session, so it coexists with `tests/` (the 3.x suite for
the legacy code that still ships for `serve-legacy` and the importer; it uses the `public` schema of the same database).
Under `pytest -n N` (pytest-xdist) every worker gets its own database (`<name>_gwN`, created and dropped by `tests/conftest.py`),
which is how CI runs: `pytest -q -n auto --dist loadfile`. Kavita/Suwayomi are mocked in the unit tests. The `tests` service
installs `requirements-dev.lock` on every run (pip cache in a named volume).

Other scripts: `dev/bench_move.py` (synthetic benchmark of moves across mounts), `dev/ui_preview.py` (the UI with mocked services,
for looking at pages; see its docstring).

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
  AO3-track-reader userscript into a valid EPUB (metadata read from the HTML, generated cover). The HTML original is deleted
  once the EPUB is in place; unusable files go to `<intake>/.failed/`. Files are written as `.part` and renamed, and only after
  they stopped changing for `pipeline.settle_seconds`. Dry-run: Updates > Simulate next run.
- Notifications: `notify.digest` merges several due messages per channel into one; `notify.quiet_hours` (`22:00-07:00`, server
  time) holds delivery until the window ends.
- Settings > Backup (or `GET /api/backup/export`, `POST /api/backup/import?dry_run=true`) exports aliases, hidden titles,
  libraries and settings as JSON; secrets (ntfy token, Discord webhook) are never exported and never imported.
- Tests: pass the pytest args with `-e PYTEST_ARGS="tests/v4 -q"` to `docker compose run`, or as an environment variable as above.

## Dependencies and lock files

`requirements.txt` (runtime) and `requirements-dev.txt` (test tools) list the direct dependencies. The Docker image installs
`requirements.lock` and CI and the test container install `requirements-dev.lock`: the same packages plus every transitive
dependency, with hashes (`pip install --require-hashes`). After editing a `requirements*.txt`, regenerate both:

    dev/update-locks.sh        # uses uv when it is the pinned version, otherwise Docker

Dependabot (`.github/dependabot.yml`) opens weekly PRs (minor and patch updates grouped, a 3 day cooldown, Python 3.12 itself
is not bumped). It only edits the `.txt` files, so `.github/workflows/dependabot-locks.yml` regenerates the locks on its
branch and pushes them with a deploy key (Dependabot secret `LOCKS_DEPLOY_KEY`), so CI runs on that commit. If that workflow fails, or for your own dependency change:

    gh pr checkout <number> && dev/update-locks.sh && git commit -am "Regenerate lock files" && git push

Keep `UV_VERSION` in `dev/update-locks.sh` in step with the check (CI reads it from there).
