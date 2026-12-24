""""EZSP Protocol version 17 protocol handler."""
from __future__ import annotations

import logging

from bellows.exception import InvalidCommandError

from . import commands
from ..v16 import EZSPv16

LOGGER = logging.getLogger(__name__)


class EZSPv17(EZSPv16):
    """EZSP Version 17 Protocol version handler."""

    VERSION = 17
    COMMANDS = commands.COMMANDS

    async def clear_gp_tables(self) -> None:
        try:
            await self.gpSinkTableClearAll()
            await self.gpClearProxyTable()
        except InvalidCommandError:
            LOGGER.debug("The NCP has no Green Power tables")
