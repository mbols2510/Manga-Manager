"""MM_HOME_IP=auto: learn the public address this server connects from, which the login limit treats as home."""
from __future__ import annotations

import asyncio
import ipaddress
import logging

import httpx

from .login_limit import LoginLimiter

log = logging.getLogger(__name__)
URL = "https://www.cloudflare.com/cdn-cgi/trace"
INTERVAL = 600


def parse_trace(text: str) -> str | None:
    for line in text.splitlines():
        if line.startswith("ip="):
            try:
                return str(ipaddress.ip_address(line[3:].strip()))
            except ValueError:
                return None
    return None


async def refresh(limiter: LoginLimiter, transport: httpx.AsyncBaseTransport | None = None) -> None:
    """A failed lookup keeps the last address."""
    try:
        async with httpx.AsyncClient(timeout=10, transport=transport) as http:
            resp = await http.get(URL)
        ip = parse_trace(resp.text) if resp.status_code == 200 else None
    except httpx.HTTPError:
        ip = None
    if not ip:
        log.warning("could not look up the home address")
    elif ip != limiter.home_ip:
        log.info("home address for the login limit: %s", ip)
        limiter.home_ip = ip


async def watch(limiter: LoginLimiter) -> None:
    while True:
        await refresh(limiter)
        await asyncio.sleep(INTERVAL)
