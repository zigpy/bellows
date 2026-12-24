from __future__ import annotations

from unittest.mock import AsyncMock

from bellows.ezsp.protocol import ProtocolHandler


def mock_ezsp_commands(ezsp: ProtocolHandler) -> None:
    """Replace all commands of a protocol handler with mocks."""

    class MockedProtocolHandler(type(ezsp)):
        # There are over 200 commands and creating a mock is slow, so each one is only
        # created when it is first used
        def __getattr__(self, name: str) -> AsyncMock:
            if name not in self.COMMANDS:
                raise AttributeError(f"{name} not found in COMMANDS")

            # TODO: make this end-to-end instead of relying on this serialization hack
            async def fake_sender(*args, **kwargs):
                # Trigger an exception early
                self._ezsp_frame(name, *args, **kwargs)

            mock = AsyncMock(wraps=fake_sender)
            setattr(self, name, mock)

            return mock

    ezsp.__class__ = MockedProtocolHandler
