"""python -m manga_manager.app  (or: python -m manga_manager serve-v4) -> uvicorn on 0.0.0.0:8080 (PORT overrides).

Behind a reverse proxy (Traefik, Caddy, nginx) the X-Forwarded-Proto/For headers are trusted from private network
addresses by default, and the visitor is the right-most address that is not one of them, so a faked header is
ignored. FORWARDED_ALLOW_IPS (comma separated addresses or networks) replaces the list: add your CDN's ranges, or a
proxy with a public address. A proxy that is not on it makes every visitor look like the proxy."""
import logging
import os

import uvicorn

DEFAULT_FORWARDED_ALLOW_IPS = "127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,::1,fc00::/7"


def serve() -> int:
    # uvicorn only sets up its own loggers; without this the app's INFO lines (job results, /tools request timings,
    # Doubles refusals) never reach `docker logs`. LOG_LEVEL=WARNING quiets them again.
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("manga_manager").setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())
    uvicorn.run("manga_manager.app.factory:create_app", factory=True, host="0.0.0.0",
                port=int(os.environ.get("PORT", "8080")),
                proxy_headers=True, forwarded_allow_ips=os.environ.get("FORWARDED_ALLOW_IPS", DEFAULT_FORWARDED_ALLOW_IPS))
    return 0


if __name__ == "__main__":
    raise SystemExit(serve())
