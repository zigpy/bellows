""""EZSP Protocol version 19 protocol handler."""
from __future__ import annotations

from . import commands
from ..v18 import EZSPv18


class EZSPv19(EZSPv18):
    """EZSP Version 19 Protocol version handler."""

    VERSION = 19
    COMMANDS = commands.COMMANDS
