import asyncio
import contextlib
import signal
import sqlite3
import threading
from unittest.mock import AsyncMock, MagicMock

from click.testing import CliRunner
import pytest
import zigpy.endpoint

import bellows.cli
from bellows.cli import util
from bellows.cli.main import main
import bellows.types as t
import bellows.zigbee.application

# Just being able to import is a small test..


@pytest.fixture
def no_current_event_loop():
    """Run the test with no current event loop, as the CLI's entry point does."""
    asyncio.set_event_loop(None)
    yield
    asyncio.set_event_loop(None)


def test_background_without_current_loop(no_current_event_loop):
    calls = []

    @util.background
    async def command(arg):
        calls.append((arg, asyncio.get_running_loop()))

    command("value")

    assert len(calls) == 1
    assert calls[0][0] == "value"
    assert calls[0][1].is_closed()


def test_app_without_current_loop(no_current_event_loop, monkeypatch):
    application = MagicMock()
    application.shutdown = AsyncMock()
    setup_application = AsyncMock(return_value=application)
    monkeypatch.setattr(util, "setup_application", setup_application)

    calls = []

    async def command(ctx, arg):
        calls.append((ctx.obj["app"], arg))

    ctx = MagicMock()
    ctx.obj = {
        "device": "/dev/null",
        "baudrate": 115200,
        "flow_control": None,
        "database_file": None,
    }

    util.app(command)(ctx, "value")

    assert calls == [(application, "value")]
    assert setup_application.await_count == 1
    assert application.shutdown.await_count == 1


def test_devices_without_current_loop(no_current_event_loop, tmp_path):
    database = tmp_path / "zigbee.db"

    async def populate():
        app = await bellows.zigbee.application.ControllerApplication.new(
            {"database_path": str(database), "device": {"path": "/dev/null"}},
            start_radio=False,
        )
        dev = app.add_device(t.EUI64.convert("00:11:22:33:44:55:66:77"), 0x1234)
        ep = dev.add_endpoint(1)
        ep.profile_id = 260
        ep.device_type = 0x0100
        ep.add_input_cluster(0x0006)
        ep.status = zigpy.endpoint.Status.ZDO_INIT
        app.device_initialized(dev)
        await app.shutdown()

    asyncio.run(populate())

    result = CliRunner().invoke(
        main, ["-d", "/dev/null", "devices", "-D", str(database)]
    )

    assert result.exit_code == 0, result.output
    assert "IEEE: 00:11:22:33:44:55:66:77" in result.output
    assert "NWK: 0x1234" in result.output
    assert "On/Off (6)" in result.output


@pytest.mark.parametrize(
    ("command", "start", "stop"),
    [
        ("tone", "mfglibStartTone", "mfglibStopTone"),
        ("stream", "mfglibStartStream", "mfglibStopStream"),
    ],
)
def test_mfglib_cleanup_on_interrupt(
    no_current_event_loop, monkeypatch, command, start, stop
):
    if threading.current_thread() is not threading.main_thread():
        pytest.skip("asyncio.run only handles SIGINT in the main thread")

    # `asyncio.run` turns Ctrl-C into a cancellation of the main task only when the
    # default SIGINT handler is installed
    previous_handler = signal.signal(signal.SIGINT, signal.default_int_handler)

    ezsp = MagicMock()
    for name in ("mfglibStart", "mfglibSetChannel", "mfglibSetPower"):
        setattr(ezsp, name, AsyncMock(return_value=[0]))

    def press_ctrl_c():
        signal.raise_signal(signal.SIGINT)
        return [0]

    setattr(ezsp, start, AsyncMock(side_effect=press_ctrl_c))
    setattr(ezsp, stop, AsyncMock(return_value=[0]))
    ezsp.mfglibEnd = AsyncMock(return_value=[0])
    ezsp.disconnect = AsyncMock()
    monkeypatch.setattr(util, "setup", AsyncMock(return_value=ezsp))

    try:
        result = CliRunner().invoke(
            main, ["-d", "/dev/null", command, "-c", "15", "-p", "0"]
        )
    finally:
        signal.signal(signal.SIGINT, previous_handler)

    assert result.exit_code == 0, result.output
    assert "Streamed on channel 15" in result.output
    assert getattr(ezsp, stop).await_count == 1
    assert ezsp.mfglibEnd.await_count == 1
    assert ezsp.disconnect.await_count == 1


@pytest.mark.parametrize(
    ("command", "start", "stop", "failing"),
    [
        ("tone", "mfglibStartTone", "mfglibStopTone", "mfglibStopTone"),
        ("tone", "mfglibStartTone", "mfglibStopTone", "mfglibEnd"),
        ("stream", "mfglibStartStream", "mfglibStopStream", "mfglibStopStream"),
        ("stream", "mfglibStartStream", "mfglibStopStream", "mfglibEnd"),
    ],
)
def test_mfglib_cleanup_disconnects_when_a_step_fails(
    no_current_event_loop, monkeypatch, command, start, stop, failing
):
    ezsp = MagicMock()
    for name in ("mfglibStart", "mfglibSetChannel", "mfglibSetPower"):
        setattr(ezsp, name, AsyncMock(return_value=[0]))

    # Starting fails, then a cleanup step times out: the later steps still run
    setattr(ezsp, start, AsyncMock(return_value=[1]))
    setattr(ezsp, stop, AsyncMock(return_value=[0]))
    ezsp.mfglibEnd = AsyncMock(return_value=[0])
    getattr(ezsp, failing).side_effect = asyncio.TimeoutError
    ezsp.disconnect = AsyncMock()
    monkeypatch.setattr(util, "setup", AsyncMock(return_value=ezsp))

    result = CliRunner().invoke(
        main, ["-d", "/dev/null", command, "-c", "15", "-p", "0"]
    )

    assert isinstance(result.exception, asyncio.TimeoutError)
    assert getattr(ezsp, stop).await_count == 1
    assert ezsp.mfglibEnd.await_count == 1
    assert ezsp.disconnect.await_count == 1


@pytest.mark.parametrize(
    ("args", "exit_code"),
    [
        (["5"], 0),
        (["--all"], 0),
        (["CONFIG_PACKET_BUFFER_COUNT=1"], 0),
        (["NOT_A_CONFIG=1"], 2),
    ],
)
def test_config_disconnects(no_current_event_loop, monkeypatch, args, exit_code):
    ezsp = MagicMock()
    ezsp.getConfigurationValue = AsyncMock(return_value=[t.EzspStatus.SUCCESS, 1])
    ezsp.setConfigurationValue = AsyncMock(return_value=[t.EzspStatus.SUCCESS])
    ezsp.disconnect = AsyncMock()
    monkeypatch.setattr(util, "setup", AsyncMock(return_value=ezsp))

    result = CliRunner().invoke(main, ["-d", "/dev/null", "config", *args])

    assert result.exit_code == exit_code, result.output
    assert ezsp.disconnect.await_count == 1


def test_devices_closes_database_when_loading_fails(no_current_event_loop, tmp_path):
    database = tmp_path / "zigbee.db"

    async def populate():
        app = await bellows.zigbee.application.ControllerApplication.new(
            {"database_path": str(database), "device": {"path": "/dev/null"}},
            start_radio=False,
        )
        await app.shutdown()

    asyncio.run(populate())

    # A device row with an invalid status makes loading the database fail
    with contextlib.closing(sqlite3.connect(database)) as conn:
        (table,) = conn.execute(
            "SELECT name FROM sqlite_master"
            " WHERE type = 'table' AND name LIKE 'zigbee_devices%'"
        ).fetchone()
        conn.execute(
            f"INSERT INTO {table} VALUES (?, ?, ?, ?)",
            ("00:11:22:33:44:55:66:77", 0x1234, 99, 0),
        )
        conn.commit()

    threads_before = set(threading.enumerate())
    result = CliRunner().invoke(
        main, ["-d", "/dev/null", "devices", "-D", str(database)]
    )

    assert isinstance(result.exception, ValueError)

    # The database's worker thread is not a daemon: left running, it would keep the
    # process from exiting
    for thread in set(threading.enumerate()) - threads_before:
        thread.join(timeout=5)
        assert thread.daemon or not thread.is_alive(), thread
