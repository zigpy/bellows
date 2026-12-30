""""EZSP Protocol version 16 protocol handler."""
from __future__ import annotations

from . import commands
from ..v14 import EZSPv14


class EZSPv16(EZSPv14):
    """EZSP Version 16 Protocol version handler."""

    VERSION = 16
    COMMANDS = commands.COMMANDS
