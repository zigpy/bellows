import asyncio
from unittest.mock import AsyncMock, patch

from click.testing import CliRunner
import pytest

from bellows.cli.main import main


@pytest.fixture
def cli_loop():
    """Provide the current event loop that the synchronous CLI commands run in."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    yield loop
    asyncio.set_event_loop(None)
    loop.close()


@pytest.mark.parametrize(
    ("flow_control", "xonxoff", "rtscts"),
    [("hardware", False, True), ("software", True, False), ("none", True, False)],
)
@pytest.mark.parametrize(
    "command",
    [
        ["info"],
        ["config", "--all"],
        ["bootloader"],
        ["join"],
        ["leave"],
        ["tone", "-c", "15", "-p", "8"],
        ["stream", "-c", "15", "-p", "8"],
    ],
)
def test_flow_control(cli_loop, command, flow_control, xonxoff, rtscts):
    """Commands talking to the NCP directly open the port with `--flow-control`."""
    create_serial_connection = AsyncMock(side_effect=OSError("Port is not opened"))

    with patch("zigpy.serial.create_serial_connection", create_serial_connection):
        result = CliRunner().invoke(
            main, ["-d", "/dev/null", "--flow-control", flow_control] + command
        )

    assert isinstance(result.exception, OSError)
    assert len(create_serial_connection.mock_calls) == 1

    kwargs = create_serial_connection.mock_calls[0].kwargs
    assert kwargs["xonxoff"] is xonxoff
    assert kwargs["rtscts"] is rtscts
