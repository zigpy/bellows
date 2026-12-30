import asyncio
import signal
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import click
from click.testing import CliRunner
import pytest
import zigpy.appdb
import zigpy.device
import zigpy.endpoint
import zigpy.types as zigpy_t
import zigpy.zdo.types as zdo_t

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


@pytest.mark.parametrize("stop_error", [None, asyncio.TimeoutError])
@pytest.mark.parametrize(
    ("command", "start", "stop"),
    [
        ("tone", "mfglibStartTone", "mfglibStopTone"),
        ("stream", "mfglibStartStream", "mfglibStopStream"),
    ],
)
def test_mfglib_cleanup_on_interrupt(
    no_current_event_loop, monkeypatch, command, start, stop, stop_error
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

    def stop_transmitting():
        click.echo("Stopping", err=True)
        if stop_error is not None:
            raise stop_error
        return [0]

    setattr(ezsp, start, AsyncMock(side_effect=press_ctrl_c))
    setattr(ezsp, stop, AsyncMock(side_effect=stop_transmitting))
    ezsp.mfglibEnd = AsyncMock(return_value=[0])
    ezsp.disconnect = AsyncMock()
    monkeypatch.setattr(util, "setup", AsyncMock(return_value=ezsp))

    try:
        result = CliRunner().invoke(
            main, ["-d", "/dev/null", command, "-c", "15", "-p", "0"]
        )
    finally:
        signal.signal(signal.SIGINT, previous_handler)

    if stop_error is None:
        assert result.exit_code == 0, result.output
    else:
        assert isinstance(result.exception, stop_error)

    # The duration is taken when Ctrl-C arrives, not after the cleanup, and is printed
    # even if the cleanup fails
    before_cleanup, _, _ = result.output.partition("Stopping")
    assert "Streamed on channel 15" in before_cleanup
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


def _new_database(path):
    async def create():
        app = await bellows.zigbee.application.ControllerApplication.new(
            {"database_path": str(path), "device": {"path": "/dev/null"}},
            start_radio=False,
        )
        await app.shutdown()

    asyncio.run(create())


def _assert_no_new_threads(threads_before):
    # The database's and the serial connection's worker threads are not daemons: left
    # running, they would keep the process from exiting
    for thread in set(threading.enumerate()) - threads_before:
        thread.join(timeout=5)
        assert thread.daemon or not thread.is_alive(), thread


def test_devices_closes_database_when_loading_fails(
    no_current_event_loop, monkeypatch, tmp_path
):
    database = tmp_path / "zigbee.db"
    _new_database(database)
    monkeypatch.setattr(
        zigpy.appdb.PersistingListener, "load", AsyncMock(side_effect=ValueError)
    )

    threads_before = set(threading.enumerate())
    result = CliRunner().invoke(
        main, ["-d", "/dev/null", "devices", "-D", str(database)]
    )

    assert isinstance(result.exception, ValueError)
    _assert_no_new_threads(threads_before)


@pytest.mark.parametrize("fail_in", ["load", "startup"])
def test_app_command_closes_database_when_startup_fails(
    no_current_event_loop, monkeypatch, tmp_path, fail_in
):
    database = tmp_path / "zigbee.db"
    _new_database(database)
    if fail_in == "load":
        monkeypatch.setattr(
            zigpy.appdb.PersistingListener, "load", AsyncMock(side_effect=ValueError)
        )
        expected = ValueError
    else:
        # The real failure for a missing or busy port
        expected = OSError

    threads_before = set(threading.enumerate())
    result = CliRunner().invoke(
        main, ["-d", "/dev/null", "permit", "-D", str(database)]
    )

    assert isinstance(result.exception, expected), result.exception
    _assert_no_new_threads(threads_before)


@pytest.mark.parametrize(
    "args", [["config", "5"], ["tone", "-c", "15", "-p", "0"], ["info"]]
)
def test_setup_disconnects_on_interrupt_during_connect(
    no_current_event_loop, monkeypatch, args
):
    if threading.current_thread() is not threading.main_thread():
        pytest.skip("asyncio.run only handles SIGINT in the main thread")

    previous_handler = signal.signal(signal.SIGINT, signal.default_int_handler)

    ezsp = MagicMock()
    ezsp.disconnect = AsyncMock()

    async def connect(self):
        # Ctrl-C while the radio is being reset: the port is open, `connect()` hasn't
        # returned yet
        self._ezsp = ezsp
        signal.raise_signal(signal.SIGINT)
        await asyncio.sleep(3600)

    monkeypatch.setattr(
        bellows.zigbee.application.ControllerApplication, "connect", connect
    )

    try:
        result = CliRunner().invoke(main, ["-d", "/dev/null", *args])
    finally:
        signal.signal(signal.SIGINT, previous_handler)

    assert not isinstance(result.exception, AssertionError), result.output
    assert ezsp.disconnect.await_count == 1


@pytest.mark.parametrize(
    ("command", "zdo_command"),
    [("bind", zdo_t.ZDOCmd.Bind_req), ("unbind", zdo_t.ZDOCmd.Unbind_req)],
)
def test_zdo_bind_unbind(no_current_event_loop, tmp_path, command, zdo_command):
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
