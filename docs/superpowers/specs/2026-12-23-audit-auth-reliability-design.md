# Audit fixes S1–S3, R1, R5 (5.1.1)

## Why
Password guessing on the public login is effectively unlimited (`/api/*` has no limit at all), and an admin
login can run commands in the container. A database error can silently stop a scheduled job, and one bad
notification URL stops the whole queue.

## Approaches
1. **Limiter inside the app (chosen).** Covers `/login` and `/api`, every route to the app. Needs code.
2. Cloudflare rate limit only. No code, but direct and LAN access stay open. Added on top, not instead.
3. Traefik rate limit. Limits requests, not failed logins; cannot tell guesses from normal API use.

## Design
**One limiter** used by `/login` and HTTP Basic:
- 8 failures per 10 minutes per (address, user name), as today.
- 30 failures per 10 minutes per user name. Known addresses are exempt from this cap only: an address that
  logged in successfully since the last restart, and the home public address.
- 30 failures per 10 minutes per address across user names, with the same exemptions (added after review).
- A success removes only its own attempt. An error while checking is not a failure.
- The attempt is recorded before any `await`, so parallel requests cannot slip past.
- User names are capped at 64 characters and the table at a fixed size (S10, same code).

**Home address:** `MM_HOME_IP=auto` makes the app ask `https://www.cloudflare.com/cdn-cgi/trace` for its public
address and refresh it every 10 minutes. Off by default. A failed lookup keeps the last value. IPv4: home
visitors arriving over IPv6 are still covered by the "logged in before" rule.

**Real visitor address:** today the app sees Cloudflare's addresses (confirmed in the container log).
- Traefik: `forwardedHeaders.trustedIPs` = Cloudflare ranges on `websecure`.
- App: `FORWARDED_ALLOW_IPS` default changes from `*` to the private ranges; ws-server adds the Cloudflare ranges.
  The app then takes the right-most untrusted address, so a faked `X-Forwarded-For` is ignored.

**S3:** scrypt runs in a worker thread, at most 4 at a time.

**R1:** `Runner._loop` catches and logs any error from `run()` and carries on.

**R5:** an unexpected error while sending one notification counts as that row's failure; the rest are sent.

## Not in scope
The other audit findings (S4–S12, R2–R4, R6–R12, low).

## Delivery
Tests first. Pull request, merge, release 5.1.1, update the ws-server container. Cloudflare rate limit once the
key file exists (the plan's limits are checked first).
