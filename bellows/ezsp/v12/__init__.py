""""EZSP Protocol version 12 protocol handler."""

from . import commands
from ..v11 import EZSPv11


class EZSPv12(EZSPv11):
    """EZSP Version 12 Protocol version handler."""

    VERSION = 12
    COMMANDS = commands.COMMANDS
