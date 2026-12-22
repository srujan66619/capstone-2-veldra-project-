"""CLI entrypoint for ``python -m server`` using stdio transport."""

from __future__ import annotations

import logging
import sys

from . import create_server


def main() -> None:
    # Keep stdout strictly reserved for JSON-RPC frames.
    logging.basicConfig(
        level=logging.WARNING,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
        force=True,
    )
    server = create_server()
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
