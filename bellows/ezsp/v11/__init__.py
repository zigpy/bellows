""""EZSP Protocol version 11 protocol handler."""

from . import commands
from ..v10 import EZSPv10


class EZSPv11(EZSPv10):
    """EZSP Version 11 Protocol version handler."""

    VERSION = 11
    COMMANDS = commands.COMMANDS
