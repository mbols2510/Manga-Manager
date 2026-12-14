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

## Manual steps for the `full` profile

Kavita (http://127.0.0.1:25000): create the admin account, add libraries pointing at `/manga/...` and `/books/...`,
then Admin > Users > API key (Settings > Account) for `kavita.api_key`.

Suwayomi (http://127.0.0.1:24567): add a few manga to the library, create categories (for example Regular, Novels),
assign manga to them. Nothing else is required; auth is off unless you enable it.

Tear down: `docker compose -f dev/compose.test.yml --profile full --profile test down -v`.
