import asyncio
from unittest.mock import AsyncMock, patch

from click.testing import CliRunner
import pytest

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
