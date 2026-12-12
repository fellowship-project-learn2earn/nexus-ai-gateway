"""Run the gateway: `python -m nexus_gateway` or `nexus-gateway`. HOST/PORT/LOG_LEVEL from the environment."""
from __future__ import annotations

import logging
import os


def main() -> None:
    import uvicorn

    from .app import create_app

    level = os.environ.get("LOG_LEVEL", "info").lower()
    logging.basicConfig(level=level.upper(), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    uvicorn.run(create_app(), host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "8080")),
                log_level=level, proxy_headers=True, forwarded_allow_ips="*")


if __name__ == "__main__":
    main()
