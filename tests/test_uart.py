import asyncio
from asyncio import timeout as asyncio_timeout
import threading
import time
from unittest.mock import AsyncMock, MagicMock, call, patch, sentinel

import pytest
import zigpy.config as conf
import zigpy.serial

from bellows import uart
import bellows.types as t


@pytest.mark.parametrize(
    ("flow_control", "xonxoff", "rtscts"),
    [
        (None, True, False),
        ("software", True, False),
        ("hardware", False, True),
    ],
)
async def test_connect(flow_control, xonxoff, rtscts, monkeypatch):
    appmock = MagicMock()
    transport = MagicMock()
    connect_kwargs = {}

    async def mockconnect(loop, protocol_factory, **kwargs):
        connect_kwargs.update(kwargs)
        protocol = protocol_factory()
        loop.call_soon(protocol.connection_made, transport)
        return None, protocol

    monkeypatch.setattr(zigpy.serial, "create_serial_connection", mockconnect)
    gw = await uart.connect(
        conf.SCHEMA_DEVICE(
            {
                conf.CONF_DEVICE_PATH: "/dev/serial",
                conf.CONF_DEVICE_BAUDRATE: 115200,
                conf.CONF_DEVICE_FLOW_CONTROL: flow_control,
            }
        ),
        appmock,
        use_thread=False,
    )

    assert connect_kwargs["xonxoff"] is xonxoff
    assert connect_kwargs["rtscts"] is rtscts

    threads = [t for t in threading.enumerate() if "bellows" in t.name]
    assert len(threads) == 0
    gw.close()


async def test_connect_threaded(monkeypatch):
    appmock = MagicMock()
    transport = MagicMock()

    async def mockconnect(loop, protocol_factory, **kwargs):
        protocol = protocol_factory()
        loop.call_soon(protocol.connection_made, transport)
        return None, protocol

    monkeypatch.setattr(zigpy.serial, "create_serial_connection", mockconnect)

    def on_transport_close():
        gw.connection_lost(None)

    transport.close.side_effect = on_transport_close
    gw = await uart.connect(
        conf.SCHEMA_DEVICE(
            {conf.CONF_DEVICE_PATH: "/dev/serial", conf.CONF_DEVICE_BAUDRATE: 115200}
        ),
        appmock,
    )

    # Need to close to release thread
    gw.close()

    # Ensure all threads are cleaned up
    [t.join(1) for t in threading.enumerate() if "bellows" in t.name]
    threads = [t for t in threading.enumerate() if "bellows" in t.name]
    assert len(threads) == 0


async def test_connect_threaded_failure(monkeypatch):
    appmock = MagicMock()
    transport = MagicMock()

    mockconnect = AsyncMock()
    mockconnect.side_effect = OSError

    monkeypatch.setattr(zigpy.serial, "create_serial_connection", mockconnect)

    def on_transport_close():
        gw.connection_lost(None)

    transport.close.side_effect = on_transport_close
    with pytest.raises(OSError):
        gw = await uart.connect(
            conf.SCHEMA_DEVICE(
                {
                    conf.CONF_DEVICE_PATH: "/dev/serial",
                    conf.CONF_DEVICE_BAUDRATE: 115200,
                }
            ),
            appmock,
        )

    # Ensure all threads are cleaned up
    [t.join(1) for t in threading.enumerate() if "bellows" in t.name]
    threads = [t for t in threading.enumerate() if "bellows" in t.name]
    assert len(threads) == 0


async def test_connect_threaded_failure_cancellation_propagation(monkeypatch):
    appmock = MagicMock()

    async def mock_connect(loop, protocol_factory, *args, **kwargs):
        protocol = protocol_factory()
        transport = AsyncMock()

        protocol.connection_made(transport)

        return transport, protocol

    with patch("bellows.uart.zigpy.serial.create_serial_connection", mock_connect):
        gw = await uart.connect(
            conf.SCHEMA_DEVICE(
                {
                    conf.CONF_DEVICE_PATH: "/dev/serial",
                    conf.CONF_DEVICE_BAUDRATE: 115200,
                }
            ),
            appmock,
            use_thread=True,
        )

    # Begin waiting for the startup reset
    wait_for_reset = gw.wait_for_startup_reset()

    # But lose connection halfway through
    asyncio.get_running_loop().call_later(0.1, gw.connection_lost, RuntimeError())

    # Cancellation should propagate to the outer loop
    with pytest.raises(RuntimeError):
        await wait_for_reset

    # Ensure all threads are cleaned up
    [t.join(1) for t in threading.enumerate() if "bellows" in t.name]
    threads = [t for t in threading.enumerate() if "bellows" in t.name]
    assert len(threads) == 0


def threaded_device_config(port: int) -> dict:
    return conf.SCHEMA_DEVICE(
        {
            conf.CONF_DEVICE_PATH: f"socket://127.0.0.1:{port}",
            conf.CONF_DEVICE_BAUDRATE: 115200,
        }
    )


@pytest.fixture
async def worker():
    """Track the worker thread of `connect()`.

    A test that fails doesn't leave the thread behind: it would hang the interpreter at
    exit.
    """
    threads = []
    thread_init = uart.EventLoopThread.__init__

    def track_thread(self):
        thread_init(self)
        threads.append(self)

    async def wait_for_exit():
        (thread,) = threads
        async with asyncio_timeout(2):
            await asyncio.shield(thread.thread_complete)

    with patch.object(uart.EventLoopThread, "__init__", track_thread):
        yield wait_for_exit

    for thread in threads:
        thread.force_stop()


@pytest.fixture
async def device_server():
    """TCP server that reports every client that connected and disconnected again."""
    disconnects = asyncio.Queue()

    async def handle_client(reader, writer):
        await reader.read()
        writer.close()
        disconnects.put_nowait(writer)

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
    yield server.sockets[0].getsockname()[1], disconnects
    server.close()


async def test_connect_threaded_cancelled_by_worker_teardown(worker):
    """The worker cancelling `_connect()` itself is reported as a lost connection."""

    async def lost(config, api, thread):
        thread.force_stop()
        await asyncio.get_running_loop().create_future()

    with patch.object(uart, "_connect", lost):
        with pytest.raises(ConnectionResetError, match="lost while connecting"):
            async with asyncio_timeout(1):
                await uart.connect(
                    threaded_device_config(1), MagicMock(), use_thread=True
                )

    await worker()


async def test_connect_threaded_cancelled_while_opening(worker):
    """The worker outlives a cancelled `connect()` until the port is closed again."""
    loop = asyncio.get_running_loop()
    opening = asyncio.Event()
    port_closed = False

    async def create_serial_connection(worker_loop, *args, **kwargs):
        nonlocal port_closed
        loop.call_soon_threadsafe(opening.set)

        try:
            await worker_loop.create_future()
        finally:
            # serialx closes the port in the background and waits for it
            await asyncio.sleep(0.05)
            port_closed = True

    with patch.object(
        uart.zigpy.serial, "create_serial_connection", create_serial_connection
    ):
        connect_task = asyncio.ensure_future(
            uart.connect(threaded_device_config(1), MagicMock(), use_thread=True)
        )

        async with asyncio_timeout(1):
            await opening.wait()

        connect_task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await connect_task

        await worker()

    assert port_closed


async def test_connect_threaded_cancelled_before_opening(worker):
    """`connect()` is cancelled before the worker got to starting the attempt."""
    worker_busy = threading.Event()
    run_coroutine_threadsafe = uart.EventLoopThread.run_coroutine_threadsafe
    connect_task = None

    def cancel_early(self, coroutine):
        self.loop.call_soon_threadsafe(worker_busy.wait, 1)
        future = run_coroutine_threadsafe(self, coroutine)
        connect_task.cancel()
        return future

    with patch.object(uart.EventLoopThread, "run_coroutine_threadsafe", cancel_early):
        connect_task = asyncio.ensure_future(
            uart.connect(threaded_device_config(1), MagicMock(), use_thread=True)
        )

        with pytest.raises(asyncio.CancelledError):
            await connect_task

        worker_busy.set()
        await worker()


async def test_connect_threaded_cancelled_after_opening(worker, device_server):
    """A connection is closed when `connect()` is cancelled before returning it."""
    port, disconnects = device_server
    connected = threading.Event()
    real_connect = uart._connect

    async def tracked_connect(*args):
        try:
            return await real_connect(*args)
        finally:
            connected.set()

    run_coroutine_threadsafe = uart.EventLoopThread.run_coroutine_threadsafe
    connect_task = None

    def cancel_late(self, coroutine):
        # The worker is held back until the future exists. It would be done from the
        # start otherwise, and awaiting it wouldn't suspend to be cancelled.
        future_exists = threading.Event()
        self.loop.call_soon_threadsafe(future_exists.wait, 1)
        future = run_coroutine_threadsafe(self, coroutine)
        future_exists.set()

        # The worker connects while this loop is blocked, so the cancellation comes
        # before the result is picked up
        assert connected.wait(1)
        connect_task.cancel()
        return future

    with patch.object(uart, "_connect", tracked_connect), patch.object(
        uart.EventLoopThread, "run_coroutine_threadsafe", cancel_late
    ):
        connect_task = asyncio.ensure_future(
            uart.connect(threaded_device_config(port), MagicMock(), use_thread=True)
        )

        with pytest.raises(asyncio.CancelledError):
            await connect_task

        await worker()

    async with asyncio_timeout(1):
        await disconnects.get()


@pytest.mark.parametrize("closed_late", [False, True])
async def test_connect_threaded_cancelled_after_worker_exit(worker, closed_late):
    """The worker already stopped by itself when `connect()` is cancelled."""
    run_coroutine_threadsafe = uart.EventLoopThread.run_coroutine_threadsafe
    connect_task = None

    async def lost(config, api, thread):
        thread.force_stop()

    def cancel_after_exit(self, coroutine):
        loop = self.loop

        # See `cancel_late()` in the test above
        future_exists = threading.Event()
        loop.call_soon_threadsafe(future_exists.wait, 1)
        future = run_coroutine_threadsafe(self, coroutine)
        future_exists.set()

        deadline = time.monotonic() + 1
        while not loop.is_closed() and time.monotonic() < deadline:
            time.sleep(0.001)

        assert loop.is_closed()

        if closed_late:
            # The worker closes its loop just after `connect()` looked it up
            self.loop = loop

        connect_task.cancel()
        return future

    with patch.object(uart, "_connect", lost), patch.object(
        uart.EventLoopThread, "run_coroutine_threadsafe", cancel_after_exit
    ):
        connect_task = asyncio.ensure_future(
            uart.connect(threaded_device_config(1), MagicMock(), use_thread=True)
        )

        with pytest.raises(asyncio.CancelledError):
            await connect_task

    await worker()


async def test_connect_threaded_connection_lost_before_connect_returns():
    """The connection is lost before `connect()` resumes: the worker must still stop.

    The callback that stops the worker thread used to be attached once `connect()`
    resumed. A future that had already completed by then queued it onto the worker
    loop from the wrong thread, without waking it: the thread slept forever.
    """
    loop = asyncio.get_running_loop()
    lost = loop.create_future()
    threads = []

    thread_init = uart.EventLoopThread.__init__

    def track_thread(self):
        thread_init(self)
        threads.append(self)

    async def handle_client(reader, writer):
        writer.close()

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    appmock = MagicMock()
    appmock.connection_lost.side_effect = lambda exc: lost.set_result(exc)

    run_coroutine_threadsafe = uart.EventLoopThread.run_coroutine_threadsafe

    def resume_after_loss(self, coroutine):
        future = run_coroutine_threadsafe(self, coroutine)

        async def inner():
            result = await future
            # The application has been told the connection is lost, so the worker
            # loop has already resolved the connection-done future. Give it time to
            # go idle in `select()` as well: nothing else will be dispatched to it.
            async with asyncio_timeout(1):
                await lost
            await asyncio.sleep(0.05)
            return result

        return inner()

    try:
        with patch.object(uart.EventLoopThread, "__init__", track_thread), patch.object(
            uart.EventLoopThread, "run_coroutine_threadsafe", resume_after_loss
        ):
            gw = await uart.connect(
                conf.SCHEMA_DEVICE(
                    {
                        conf.CONF_DEVICE_PATH: f"socket://127.0.0.1:{port}",
                        conf.CONF_DEVICE_BAUDRATE: 115200,
                    }
                ),
                appmock,
                use_thread=True,
            )
    finally:
        server.close()

    assert gw is not None

    # The worker thread stops on its own
    [t.join(1) for t in threading.enumerate() if "bellows" in t.name]
    leaked = [t for t in threading.enumerate() if "bellows" in t.name]

    # Never leave a stuck worker behind, even when this fails: it would hang the
    # interpreter at exit
    (thread,) = threads
    thread.force_stop()
    [t.join(1) for t in leaked]

    assert leaked == []


@pytest.mark.parametrize(
    ("path", "suppressed"),
    [
        ("esphome://example.com:6053/?port_name=Zigbee", True),
        ("/dev/serial", False),
        # A non-proxy transport is never asked to acknowledge for us
        ("socket://example.com:1234", False),
    ],
)
async def test_connect_suppress_acks(path, suppressed, monkeypatch):
    """Suppression is decided before connecting: a frame can arrive mid-handshake."""
    appmock = MagicMock()
    transport = MagicMock()
    protocols = []

    async def mockconnect(loop, protocol_factory, **kwargs):
        protocol = protocol_factory()
        protocols.append(protocol)
        assert protocol.suppress_acks is suppressed
        loop.call_soon(protocol.connection_made, transport)
        return transport, protocol

    monkeypatch.setattr(zigpy.serial, "create_serial_connection", mockconnect)

    gw = await uart.connect(
        conf.SCHEMA_DEVICE(
            {conf.CONF_DEVICE_PATH: path, conf.CONF_DEVICE_BAUDRATE: 115200}
        ),
        appmock,
        use_thread=False,
    )

    assert len(protocols) == 1
    assert protocols[0].suppress_acks is suppressed

    gw.close()


@pytest.mark.parametrize(
    ("path", "requests_mode"),
    [
        ("esphome://example.com:6053/?port_name=Zigbee", True),
        ("esphome-hass://example.com:6053/?port_name=Zigbee", True),
        ("socket://example.com:1234", False),
        ("/dev/serial", False),
    ],
)
async def test_connect_requests_ackless_mode(path, requests_mode, monkeypatch):
    """The mode is asked for by us, not carried in the stored path."""
    kwargs_seen = {}
    transport = MagicMock()

    async def mockconnect(loop, protocol_factory, **kwargs):
        kwargs_seen.update(kwargs)
        protocol = protocol_factory()
        loop.call_soon(protocol.connection_made, transport)
        return transport, protocol

    monkeypatch.setattr(zigpy.serial, "create_serial_connection", mockconnect)

    gw = await uart.connect(
        conf.SCHEMA_DEVICE(
            {conf.CONF_DEVICE_PATH: path, conf.CONF_DEVICE_BAUDRATE: 115200}
        ),
        MagicMock(),
        use_thread=False,
    )

    assert kwargs_seen.get("mode") == (uart.ACKLESS_MODE if requests_mode else None)

    gw.close()


@pytest.fixture
async def gw():
    gw = uart.Gateway(MagicMock())
    gw._transport = MagicMock()
    return gw


def test_close(gw):
    gw.close()
    assert gw._transport.close.call_count == 1


async def test_reset_timeout(gw, monkeypatch):
    monkeypatch.setattr(uart, "RESET_TIMEOUT", 0.1)
    with pytest.raises(TimeoutError):
        await gw.reset()


async def test_reset_old(gw):
    future = asyncio.get_event_loop().create_future()
    future.set_result(sentinel.result)
    gw._reset_future = future
    ret = await gw.reset()
    assert ret == sentinel.result
    gw._transport.write.assert_not_called()


def test_connection_lost_exc(gw):
    gw.connection_lost(sentinel.exception)

    conn_lost = gw._api.connection_lost
    assert conn_lost.call_count == 1
    assert conn_lost.mock_calls[0].args[0] is sentinel.exception


async def test_connection_lost_reset_error_propagation(monkeypatch):
    app = MagicMock()
    transport = MagicMock()
    transport.is_closing.return_value = False

    async def mockconnect(loop, protocol_factory, **kwargs):
        protocol = protocol_factory()
        loop.call_soon(protocol.connection_made, transport)
        return None, protocol

    monkeypatch.setattr(zigpy.serial, "create_serial_connection", mockconnect)

    def on_transport_close():
        gw.connection_lost(None)

    transport.close.side_effect = on_transport_close
    gw = await uart.connect(
        conf.SCHEMA_DEVICE(
            {conf.CONF_DEVICE_PATH: "/dev/serial", conf.CONF_DEVICE_BAUDRATE: 115200}
        ),
        app,
        use_thread=False,  # required until #484 is merged
    )

    asyncio.get_running_loop().call_later(0.1, gw.connection_lost, ValueError())

    with pytest.raises(ValueError):
        await gw.reset()

    # Need to close to release thread
    gw.close()

    # Ensure all threads are cleaned up
    [t.join(1) for t in threading.enumerate() if "bellows" in t.name]
    threads = [t for t in threading.enumerate() if "bellows" in t.name]
    assert len(threads) == 0


@pytest.mark.parametrize(
    "reset_code",
    [
        t.NcpResetCode.RESET_SOFTWARE,
        t.NcpResetCode.RESET_POWER_ON,
        t.NcpResetCode.RESET_WATCHDOG,
        t.NcpResetCode.RESET_EXTERNAL,
    ],
)
async def test_wait_for_startup_reset(gw, reset_code):
    loop = asyncio.get_running_loop()
    loop.call_later(0.01, gw.reset_received, reset_code)

    assert gw._startup_reset_future is None
    await gw.wait_for_startup_reset()
    assert gw._startup_reset_future is None


async def test_wait_for_startup_reset_failure(gw):
    assert gw._startup_reset_future is None

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(gw.wait_for_startup_reset(), 0.01)

    assert gw._startup_reset_future is None


async def test_callbacks(gw):
    gw.data_received(b"some ezsp packet")
    assert gw._api.frame_received.mock_calls == [call(b"some ezsp packet")]

    gw.error_received(t.NcpResetCode.RESET_SOFTWARE)
    assert gw._api.enter_failed_state.mock_calls == [
        call(t.NcpResetCode.RESET_SOFTWARE)
    ]


async def test_error_received_during_reset_ignored(gw):
    # Set up a reset future to simulate being in the middle of a reset
    loop = asyncio.get_running_loop()
    gw._reset_future = loop.create_future()

    # Error should be ignored (not trigger failed state)
    gw.error_received(t.NcpResetCode.ERROR_EXCEEDED_MAXIMUM_ACK_TIMEOUT_COUNT)
    assert gw._api.enter_failed_state.call_count == 0

    # Clean up
    gw._reset_future.cancel()


def test_unexpected_reset_triggers_failed_state(gw):
    # When no reset is expected, any reset should trigger failed state
    assert gw._reset_future is None
    assert gw._startup_reset_future is None

    gw.reset_received(t.NcpResetCode.RESET_SOFTWARE)
    assert gw._api.enter_failed_state.mock_calls == [
        call(t.NcpResetCode.RESET_SOFTWARE)
    ]
