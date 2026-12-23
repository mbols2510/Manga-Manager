# Audit fixes S1–S3, R1, R5 Implementation Plan

> Executed in one session (superpowers:executing-plans), test-first.

**Goal:** limit password guessing on `/login` and `/api`, and stop two errors from halting background work (5.1.1).
**Spec:** `docs/superpowers/specs/2026-12-23-audit-auth-reliability-design.md`

## Global Constraints
8 failures / 10 min per (address, user name); 30 per user name; names capped at 64; at most 4 scrypt at once;
`MM_HOME_IP=auto` off by default; no new dependencies.

## Review Focus
- Parallel API requests with the right password must all succeed.
- `Admin`, ` admin ` and `admin` share one counter.
- A garbage or failed home-address lookup keeps the last value.
- A faked left-most `X-Forwarded-For` is ignored.
- A token never reaches `last_error` through an unexpected exception.

## Task 1: limiter
- Create `manga_manager/app/login_limit.py`: `LoginLimiter(clock=time.monotonic)`,
  `async check(ip, username, verify: Callable[[], Awaitable[User | None]]) -> User | None`, raises `Blocked`;
  attribute `home_ip: str | None`. `async verify_password_async(password, stored) -> bool` in `security.py`.
- Use it in `security.authenticate` (429 + `Retry-After: 600`) and `ui/pages.login_submit`; remove the old
  throttle from `ui/session.py`.
- Tests: `tests/v4/test_login_limit.py`.

## Task 2: visitor and home address
- `__main__.py`: default `FORWARDED_ALLOW_IPS` = private ranges.
- `app/home_ip.py`: `parse_trace(text) -> str | None`, `async watch(limiter, transport=None)`; started in
  `factory.lifespan` when `MM_HOME_IP=auto`.
- Tests: same file.

## Task 3: R1 and R5
- `runner._loop` catches around `run()`; `notify.deliver_due` and digests catch per row, storing only the type name.
- Tests: `tests/v4/test_core.py`, `tests/v4/test_notify_secrets.py`.

## Task 4: release 5.1.1
Version, CHANGELOG, README, `.env.example`, compose header. Full suite, review, pull request.
