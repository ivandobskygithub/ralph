from __future__ import annotations

import asyncio
import logging

from arb.config import get_config
from arb.logging_setup import setup_logging

logger = logging.getLogger(__name__)


async def main() -> None:
    setup_logging()
    config = get_config()
    logger.info(
        "starting basketball-arb (dry_run=%s, leagues=%s)",
        config.dry_run,
        config.enabled_leagues,
    )


def main_sync() -> None:
    asyncio.run(main())


if __name__ == "__main__":
    main_sync()
