import asyncio
from unittest.mock import AsyncMock, patch

from click.testing import CliRunner
import pytest

from bellows.cli.main import main
import bellows.types as t

from .test_ezsp import make_connected_ezsp


@pytest.fixture
def cli_loop():
    """Provide the current event loop that the synchronous CLI commands run in."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    yield loop
    asyncio.set_event_loop(None)
    loop.close()


@pytest.mark.parametrize(
    ("version", "status_type", "ok"),
    [(8, t.EmberStatus, t.EmberStatus.SUCCESS), (14, t.sl_Status, t.sl_Status.OK)],
)
@pytest.mark.parametrize("command", ["info", "leave"])
@pytest.mark.parametrize("joined", [True, False])
def test_network_init_commands(cli_loop, version, status_type, ok, command, joined):
    """`info` and `leave` work with and without a network on the adapter."""
    ezsp = cli_loop.run_until_complete(make_connected_ezsp(version=version))

    stack_statuses = []

    def send_stack_status(status):
        stack_statuses.append(status)
        ezsp.handle_callback("stackStatusHandler", [status])

    async def network_init(**kwargs):
        if not joined:
            return [status_type.NOT_JOINED]

        # The network comes up some time after the response
        asyncio.get_running_loop().call_later(
            0.01, send_stack_status, status_type.NETWORK_UP
        )
        return [ok]

    async def leave_network(**kwargs):
        assert stack_statuses == [status_type.NETWORK_UP]
        asyncio.get_running_loop().call_soon(
            send_stack_status, status_type.NETWORK_DOWN
        )
        return [ok]

    ezsp._protocol.networkInit = AsyncMock(side_effect=network_init)
    ezsp._protocol.leaveNetwork = AsyncMock(side_effect=leave_network)
    ezsp._mock_commands.update(
        {
            name: AsyncMock(return_value=[name])
            for name in (
                "getEui64",
                "getNodeId",
                "networkState",
                "getNetworkParameters",
                "getCurrentSecurityState",
            )
        }
    )
    ezsp.get_board_info = AsyncMock(return_value=("Manufacturer", "Board", "8.0.0"))
    ezsp.disconnect = AsyncMock()

    with patch("bellows.cli.util.setup", AsyncMock(return_value=ezsp)):
        result = CliRunner().invoke(
            main, ["-d", "/dev/null", command], catch_exceptions=False
        )

    assert result.exit_code == 0, result.output
    assert len(ezsp.disconnect.mock_calls) == 1

    if command == "info":
        assert "getNetworkParameters" in result.output
        assert "Board name: Board" in result.output
        assert len(ezsp._protocol.leaveNetwork.mock_calls) == 0
    elif joined:
        assert len(ezsp._protocol.leaveNetwork.mock_calls) == 1
    else:
        assert "Not joined, not leaving" in result.output
        assert len(ezsp._protocol.leaveNetwork.mock_calls) == 0


def test_leave_network_not_up(cli_loop):
    """`leave` disconnects and keeps the error when the network never comes up."""
    ezsp = cli_loop.run_until_complete(make_connected_ezsp(version=14))
    ezsp._protocol.networkInit = AsyncMock(return_value=[t.sl_Status.OK])
    ezsp._protocol.leaveNetwork = AsyncMock()
    ezsp.disconnect = AsyncMock(side_effect=TypeError)

    with (
        patch("bellows.cli.util.setup", AsyncMock(return_value=ezsp)),
        patch("bellows.cli.network.NETWORK_UP_TIMEOUT_S", 0.01),
    ):
        result = CliRunner().invoke(main, ["-d", "/dev/null", "leave"])

    assert isinstance(result.exception, TimeoutError)
    assert len(ezsp._protocol.leaveNetwork.mock_calls) == 0
    assert ezsp.disconnect.await_count == 1
