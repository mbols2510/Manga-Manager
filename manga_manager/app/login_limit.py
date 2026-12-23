"""Failed-login limit shared by /login and HTTP Basic. In memory, so a restart clears it.

Three counters, all over 10 minutes: 8 failures per (address, user name); 30 per user name, so that changing address
does not give unlimited guesses; and 30 per address, so that changing the name does not queue unlimited password
hashing. The last two do not apply to the home address or to an address that has logged in as that user before, so
nobody can lock the owner out from elsewhere. IPv6 addresses count by their /64, which one machine has all of. When
many password checks are already running, only home and known addresses get another one."""
from __future__ import annotations

import asyncio
import ipaddress
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

WINDOW = 600
PAIR_LIMIT = 8
NAME_LIMIT = 30
ADDRESS_LIMIT = 30
NAME_LENGTH = 64
MAX_CHECKS = 32     # password checks running or queued for a hashing thread


def _group(ip: str) -> str:
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if address.version == 4:
        return ip
    if address.ipv4_mapped:
        return str(address.ipv4_mapped)
    return str(ipaddress.ip_network(f"{address}/64", strict=False))


class Blocked(Exception):
    pass


class LoginLimiter:
    def __init__(self, clock: Callable[[], float] = time.monotonic, max_keys: int = 10_000):
        self.home_ip: str | None = None
        self._checking = 0
        self.home_networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        self._clock, self._max = clock, max_keys
        self._fails: dict[tuple[str, ...], list[float]] = {}
        self._known: dict[tuple[str, str], None] = {}
        self._locks: dict[tuple[str, str], list] = {}      # pair -> [lock, holders and waiters]

    def size(self) -> int:
        return len(self._fails)

    def keys(self):
        return self._fails.keys()

    async def check(self, ip: str, username: str, verify: Callable[[], Awaitable[Any]]) -> Any:
        """Run `verify` (the user, or None for a wrong password) unless this caller has failed too often."""
        name = username.strip().lower()[:NAME_LENGTH]
        group = _group(ip)
        pair = (group, name)
        async with self._one_at_a_time(pair):       # parallel guesses cannot all pass the count before any fails
            capped = not self._is_home(ip) and pair not in self._known
            wide = [(("name", name), NAME_LIMIT), (("address", group), ADDRESS_LIMIT)] if capped else []
            if any(len(self._hits(key)) >= limit for key, limit in [(pair, PAIR_LIMIT), *wide]):
                raise Blocked
            if capped and self._checking >= MAX_CHECKS:
                raise Blocked                       # busy: refused at once and not counted
            stamp = self._clock()
            counted = [pair, *(key for key, _ in wide)]
            for key in counted:
                self._add(key, stamp)
            self._checking += 1
            try:
                user = await verify()
            except Exception:           # not a wrong password; a cancelled request stays counted
                self._take_back(counted, stamp)
                raise
            finally:
                self._checking -= 1
            if user:
                # only this attempt: clearing the address would let a guesser behind it start over after each login
                self._take_back(counted, stamp)
                if len(self._known) >= self._max:
                    del self._known[next(iter(self._known))]
                self._known[pair] = None
            return user

    def _take_back(self, keys: list[tuple[str, ...]], stamp: float) -> None:
        for key in keys:
            if stamp in self._fails.get(key, []):
                self._fails[key].remove(stamp)
                if not self._fails[key]:
                    del self._fails[key]

    def _is_home(self, ip: str) -> bool:
        if ip == self.home_ip:
            return True
        try:
            address = ipaddress.ip_address(ip)
        except ValueError:
            return False
        return any(address in network for network in self.home_networks)

    @asynccontextmanager
    async def _one_at_a_time(self, pair: tuple[str, str]):
        entry = self._locks.setdefault(pair, [asyncio.Lock(), 0])
        entry[1] += 1
        try:
            async with entry[0]:
                yield
        finally:
            entry[1] -= 1
            if not entry[1]:
                self._locks.pop(pair, None)

    def _hits(self, key: tuple[str, ...]) -> list[float]:
        now = self._clock()
        hits = [t for t in self._fails.get(key, []) if now - t < WINDOW]
        if hits:
            self._fails[key] = hits
        else:
            self._fails.pop(key, None)
        return hits

    def _add(self, key: tuple[str, ...], stamp: float) -> None:
        if key not in self._fails and len(self._fails) >= self._max:
            self._prune()
        self._fails.setdefault(key, []).append(stamp)

    def _prune(self) -> None:
        for key in list(self._fails):
            self._hits(key)
        if len(self._fails) >= self._max:           # keep the ones closest to (or past) their limit
            worst = sorted(self._fails, key=lambda k: (len(self._fails[k]), self._fails[k][-1]))
            for key in worst[: len(worst) // 2]:
                del self._fails[key]
