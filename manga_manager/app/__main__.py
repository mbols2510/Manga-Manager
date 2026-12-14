"""python -m manga_manager.app  (or: python -m manga_manager serve-v4) -> uvicorn on 0.0.0.0:8080 (PORT overrides).

Behind a reverse proxy (Traefik, Caddy, nginx) the X-Forwarded-Proto/For headers are trusted from any address by
default, because the container is only reachable through that proxy; set FORWARDED_ALLOW_IPS to a comma separated
list of proxy addresses to narrow it. Without this, uvicorn only trusts 127.0.0.1 and an https site is seen as http
(wrong redirects and cookie flags, rate limiting by the proxy's address)."""
import os

import uvicorn


def serve() -> int:
    uvicorn.run("manga_manager.app.factory:create_app", factory=True, host="0.0.0.0",
                port=int(os.environ.get("PORT", "8080")),
                proxy_headers=True, forwarded_allow_ips=os.environ.get("FORWARDED_ALLOW_IPS", "*"))
    return 0


if __name__ == "__main__":
    raise SystemExit(serve())
