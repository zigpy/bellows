import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from click.testing import CliRunner
import pytest
import zigpy.device
import zigpy.types as zigpy_t
import zigpy.zdo.types as zdo_t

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
    ("command", "zdo_command"),
    [("bind", zdo_t.ZDOCmd.Bind_req), ("unbind", zdo_t.ZDOCmd.Unbind_req)],
)
def test_zdo_bind_unbind(cli_loop, tmp_path, command, zdo_command):
    """`zdo bind` and `zdo unbind` send their request for the given cluster."""
    database = tmp_path / "app.db"
    database.touch()

    app = MagicMock()
    app.shutdown = AsyncMock()
    app.get_dst_address.return_value = zdo_t.MultiAddress(
        addrmode=3, ieee=zigpy_t.EUI64.convert("11:22:33:44:55:66:77:88"), endpoint=1
    )

    ieee = zigpy_t.EUI64.convert("00:0d:6f:00:05:7d:2d:34")
    device = zigpy.device.Device(app, ieee, 0x1234)
    device.add_endpoint(1).add_input_cluster(6)
    app.devices = {ieee: device}

    with (
        patch("bellows.cli.util.setup_application", AsyncMock(return_value=app)),
        patch.object(
            device, "request", AsyncMock(return_value=[zdo_t.Status.SUCCESS])
        ) as request,
    ):
        result = CliRunner().invoke(
            main,
            ["-d", "/dev/null", "zdo", "-D", str(database), str(ieee)]
            + [command, "1", "6"],
            catch_exceptions=False,
        )

    assert result.exit_code == 0, result.output
    assert "Status.SUCCESS" in result.output

    assert len(request.mock_calls) == 1
    assert request.mock_calls[0].kwargs["cluster"] == zdo_command
    # TSN, then the source IEEE, endpoint and cluster of the binding
    assert (
        request.mock_calls[0].kwargs["data"][1:12]
        == ieee.serialize() + b"\x01" + b"\x06\x00"
    )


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
