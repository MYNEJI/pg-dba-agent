"""Entry point: `uv run --env-file .env python -m mcp_server`.

stdout carries MCP protocol messages only; every log line goes to stderr.
"""

from __future__ import annotations

import logging
import sys

from mcp_server.db import ConfigError
from mcp_server.server import build_server, startup_check


def main() -> None:
    logging.basicConfig(
        stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    try:
        restricted = startup_check()
    except ConfigError as exc:
        logging.getLogger("mcp_server").error("refusing to start: %s", exc)
        sys.exit(2)
    build_server(restricted).run("stdio")


if __name__ == "__main__":
    main()
