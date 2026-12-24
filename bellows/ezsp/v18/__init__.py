""""EZSP Protocol version 18 protocol handler."""
from __future__ import annotations

from . import commands
from ..v17 import EZSPv17


class EZSPv18(EZSPv17):
    """EZSP Version 18 Protocol version handler."""

    VERSION = 18
    COMMANDS = commands.COMMANDS
