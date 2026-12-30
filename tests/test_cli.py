import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from click.testing import CliRunner
import pytest
import zigpy.device
import zigpy.types as zigpy_t
import zigpy.zdo.types as zdo_t

from bellows.cli.main import main
from bellows.ezsp import EZSP
import bellows.types as t


@pytest.fixture
def cli_loop():
    """Provide the current event loop that the synchronous CLI commands run in."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    yield loop
    asyncio.set_event_loop(None)
    loop.close()


@pytest.mark.parametrize(
    ("args", "expected_commands", "expected_output"),
    [
        (["config", "--all"], {"getConfigurationValue"}, "CONFIG_STACK_PROFILE=2"),
        (["config", "CONFIG_STACK_PROFILE"], {"getConfigurationValue"}, "2"),
        (["config", "CONFIG_STACK_PROFILE=2"], {"setConfigurationValue"}, "SUCCESS"),
        (
            ["bootloader"],
            {
                "getMfgToken",
                "getValue",
                "getStandaloneBootloaderVersionPlatMicroPhy",
                "launchStandaloneBootloader",
            },
            "bootloader launched successfully",
        ),
    ],
)
def test_commands_without_configuration(
    cli_loop, args, expected_commands, expected_output
):
    """`config` and `bootloader` leave the NCP configuration as they find it."""
    responses = {
        "version": [8, 2, 0x6700],
        "getConfigurationValue": [t.EzspStatus.SUCCESS, 2],
        "setConfigurationValue": [t.EzspStatus.SUCCESS],
        "getMfgToken": [b"\xFF" * 16],
        "getValue": [t.EzspStatus.SUCCESS, b"\x00" * 7],
        "getStandaloneBootloaderVersionPlatMicroPhy": [0x0100, 1, 2, 3],
        "launchStandaloneBootloader": [t.EmberStatus.SUCCESS],
    }

    # Every other command `ControllerApplication.connect` sends returns only a status
    command = AsyncMock(
        side_effect=lambda name, *args, **kwargs: responses.get(
            name, [t.EzspStatus.SUCCESS]
        )
    )

    with (
        patch("bellows.uart.connect"),
        patch.object(EZSP, "_command", command),
        patch.object(EZSP, "disconnect", AsyncMock()),
    ):
        result = CliRunner().invoke(
            main, ["-d", "/dev/null"] + args, catch_exceptions=False
        )

    assert result.exit_code == 0, result.output
    assert expected_output in result.output

    commands = [call.args[0] for call in command.mock_calls]
    assert set(commands) - {"version"} == expected_commands

    # Only the one value that was asked for is written
    assert commands.count("setConfigurationValue") == len(
        expected_commands & {"setConfigurationValue"}
    )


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
