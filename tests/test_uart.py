import asyncio
from asyncio import timeout as asyncio_timeout
import logging
import pickle
import signal
import socket
import struct
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch, sentinel

import pytest
import zigpy.serial

from bellows import uart
from bellows.ash import AshProtocol, NcpFailure, NcpResetCode, Reserved, RStackFrame
import bellows.types as t

DEVICE = {"path": "/dev/serial", "baudrate": 115200, "flow_control": None}


def bellows_threads():
    return [t for t in threading.enumerate() if "bellows" in t.name]


def assert_no_threads():
    [t.join(1) for t in bellows_threads()]
    assert bellows_threads() == []


@pytest.mark.parametrize(
    ("flow_control", "xonxoff", "rtscts"),
    [
        (None, True, False),
        ("software", True, False),
        ("hardware", False, True),
    ],
)
async def test_connect(flow_control, xonxoff, rtscts):
    appmock = MagicMock()
    transport = MagicMock()
    kwargs = {}

    async def mockconnect(loop, protocol_factory, **kw):
        kwargs.update(kw)
        protocol = protocol_factory()
        loop.call_soon(protocol.connection_made, transport)
        return None, protocol

    with patch("zigpy.serial.create_serial_connection", mockconnect):
        gw = await uart.connect(
            appmock,
            path="/dev/serial",
            baudrate=115200,
            flow_control=flow_control,
            isolated=False,
        )

    assert isinstance(gw, uart.Gateway)
    assert kwargs == {
        "url": "/dev/serial",
        "baudrate": 115200,
        "xonxoff": xonxoff,
        "rtscts": rtscts,
    }
    gw.close()


class MockSerial:
    """Stands in for `zigpy.serial.create_serial_connection` and remembers the worker side."""

    def __init__(self):
        self.transport = MagicMock()
        self.transport.close.side_effect = self.on_transport_close
        self.protocol = None

    async def __call__(self, loop, protocol_factory, **kwargs):
        self.protocol = protocol_factory()
        loop.call_soon(self.protocol.connection_made, self.transport)
        return self.transport, self.protocol

    def on_transport_close(self):
        self.protocol.connection_lost(None)

    def lose_connection(self, exc):
        asyncio.get_running_loop().call_soon(self.protocol.connection_lost, exc)


@pytest.fixture
def serial():
    serial = MockSerial()

    with patch("zigpy.serial.create_serial_connection", serial):
        yield serial


@pytest.fixture
def app():
    return MagicMock()


@pytest.fixture
def gateways():
    """Every `Gateway` the worker creates, since the worker does not hand them out."""
    gateways = []

    class RecordingGateway(uart.Gateway):
        def __init__(self, api):
            super().__init__(api)
            gateways.append(self)

    with patch.object(uart, "Gateway", RecordingGateway):
        yield gateways


async def in_process_worker(sock, path, baudrate, flow_control, log_levels):
    reader, writer = await asyncio.open_connection(sock=sock)

    try:
        await uart._Worker(reader, writer).run(path, baudrate, flow_control)
    finally:
        writer.close()
        await writer.wait_closed()


@pytest.fixture
def workers():
    """Runs workers on the test loop instead of in a subprocess, so mocks reach them."""
    workers = SimpleNamespace(tasks=[], worker=in_process_worker)

    async def launch(loop, sock, *args):
        task = asyncio.ensure_future(workers.worker(sock, *args))
        workers.tasks.append(task)
        return None, task

    with patch.object(uart, "_launch_worker", launch):
        yield workers


@pytest.fixture
async def isolated_gw(workers, gateways, serial, app):
    gw = await uart.connect(app, **DEVICE)
    assert isinstance(gw, uart.IsolatedGateway)

    yield gw

    async with asyncio_timeout(1):
        await gw.disconnect()

    assert workers.tasks[0].done()


async def test_connect_isolated(isolated_gw, workers, serial, app):
    async with asyncio_timeout(1):
        await isolated_gw.disconnect()

    assert serial.transport.close.call_count == 1
    assert app.connection_lost.mock_calls == [call(None)]
    assert workers.tasks[0].done()

    # A second disconnect is a no-op
    async with asyncio_timeout(1):
        await isolated_gw.disconnect()


async def test_connect_isolated_failure(workers):
    mockconnect = AsyncMock(side_effect=OSError)

    with (
        patch("zigpy.serial.create_serial_connection", mockconnect),
        pytest.raises(OSError),
    ):
        await uart.connect(MagicMock(), **DEVICE)

    assert workers.tasks[0].done()


async def test_connect_isolated_cancelled(workers):
    async def mockconnect(loop, protocol_factory, **kwargs):
        await asyncio.get_running_loop().create_future()

    with patch("zigpy.serial.create_serial_connection", mockconnect):
        task = asyncio.create_task(uart.connect(MagicMock(), **DEVICE))
        await asyncio.sleep(0.1)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

    assert workers.tasks[0].done()


async def test_connect_isolated_cancelled_after_port_opened(workers):
    transport = MagicMock()
    transport.wait_closed = AsyncMock()

    async def mockconnect(loop, protocol_factory, **kwargs):
        protocol = protocol_factory()
        loop.call_later(1, protocol.connection_made, transport)
        return transport, protocol

    with patch("zigpy.serial.create_serial_connection", mockconnect):
        task = asyncio.create_task(uart.connect(MagicMock(), **DEVICE))
        await asyncio.sleep(0.1)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

    assert transport.close.call_count == 1
    assert transport.wait_closed.mock_calls == [call()]
    assert workers.tasks[0].done()


async def test_connect_isolated_cancelled_after_connected(workers, serial, app):
    """Cancelled once the worker has connected, before `Connected` has been read here."""
    connected = asyncio.get_running_loop().create_future()
    real_connect = uart._connect

    async def _connect(api, **kwargs):
        gateway = await real_connect(api, **kwargs)
        connected.set_result(None)
        return gateway

    with patch.object(uart, "_connect", _connect):
        task = asyncio.create_task(uart.connect(app, **DEVICE))
        await connected
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

    assert serial.transport.close.call_count == 1
    assert workers.tasks[0].done()


async def test_isolated_calls_run_on_worker(isolated_gw, gateways, serial, app):
    sent = []

    async def send_data(data):
        sent.append(data)

    # `serial.protocol` is the `AshProtocol`, the gateway's transport
    serial.protocol.send_data = send_data

    await isolated_gw.send_data(b"data")
    assert sent == [b"data"]

    gateways[0].data_received(b"frame")
    gateways[0].error_received(NcpResetCode.RESET_SOFTWARE)

    # Messages arrive in order, so the events have been handled once this reply has
    await isolated_gw.send_data(b"data")

    assert app.frame_received.mock_calls == [call(b"frame")]
    assert app.enter_failed_state.mock_calls == [call(NcpResetCode.RESET_SOFTWARE)]


async def test_isolated_reset(isolated_gw, gateways, serial):
    def send_reset():
        asyncio.get_running_loop().call_soon(
            gateways[0].reset_received, NcpResetCode.RESET_SOFTWARE
        )

    serial.protocol.send_reset = send_reset

    async with asyncio_timeout(1):
        assert await isolated_gw.reset() is True


async def test_isolated_request_failure(isolated_gw, serial):
    code = NcpResetCode.ERROR_EXCEEDED_MAXIMUM_ACK_TIMEOUT_COUNT
    serial.protocol.send_data = AsyncMock(side_effect=NcpFailure(code))

    with pytest.raises(NcpFailure) as exc_info:
        await isolated_gw.send_data(b"data")

    assert exc_info.value.code == code

    serial.protocol.send_data = AsyncMock(side_effect=ValueError("odd"))

    with pytest.raises(RuntimeError, match="ValueError: odd"):
        await isolated_gw.send_data(b"data")


async def test_isolated_connection_lost(isolated_gw, serial, app):
    wait_for_reset = asyncio.ensure_future(isolated_gw.wait_for_startup_reset())
    await asyncio.sleep(0.1)
    serial.lose_connection(RuntimeError("boom"))

    # The failure propagates to the application loop
    with pytest.raises(RuntimeError, match="boom"):
        async with asyncio_timeout(1):
            await wait_for_reset

    async with asyncio_timeout(1):
        await isolated_gw.disconnect()

    assert len(app.connection_lost.mock_calls) == 1
    (exc,) = app.connection_lost.mock_calls[0].args
    assert isinstance(exc, RuntimeError) and exc.args == ("boom",)

    # Later calls fail with the transport's error as their cause
    with pytest.raises(ConnectionResetError) as exc_info:
        await isolated_gw.send_data(b"data")

    assert isinstance(exc_info.value.__cause__, RuntimeError)
    assert exc_info.value.__cause__.args == ("boom",)


async def test_isolated_call_after_disconnect(isolated_gw):
    async with asyncio_timeout(1):
        await isolated_gw.disconnect()

    with pytest.raises(ConnectionResetError) as exc_info:
        await isolated_gw.reset()

    assert exc_info.value.__cause__ is None


async def test_isolated_call_after_connection_lost_on_worker(isolated_gw, serial, app):
    """A call queued before the loss is delivered here fails instead of hanging."""
    lost = asyncio.get_running_loop().create_future()
    app.connection_lost.side_effect = lambda exc: lost.set_result(exc)

    # Lose the connection on the worker and queue a call behind it, before the application
    # loop has been told
    serial.lose_connection(None)
    send = asyncio.ensure_future(isolated_gw.send_data(b"data"))

    with pytest.raises(ConnectionResetError):
        async with asyncio_timeout(1):
            await send

    async with asyncio_timeout(1):
        await lost


async def test_isolated_stuck_task_on_shutdown(isolated_gw, serial):
    async def wait_forever(data):
        await asyncio.get_running_loop().create_future()

    serial.protocol.send_data = wait_forever

    send = asyncio.ensure_future(isolated_gw.send_data(b"data"))
    await asyncio.sleep(0.1)
    serial.lose_connection(RuntimeError("boom"))

    # Cancelled by the worker during shutdown, so the caller sees a connection error
    with pytest.raises(ConnectionResetError) as exc_info:
        async with asyncio_timeout(1):
            await send

    assert isinstance(exc_info.value.__cause__, RuntimeError)


async def test_isolated_caller_cancellation(isolated_gw, serial):
    cancelled = asyncio.get_running_loop().create_future()

    async def wait_forever(data):
        try:
            await asyncio.get_running_loop().create_future()
        except asyncio.CancelledError:
            cancelled.set_result(None)
            raise

    serial.protocol.send_data = wait_forever

    with pytest.raises(TimeoutError):
        async with asyncio_timeout(0.1):
            await isolated_gw.send_data(b"data")

    # The cancellation reached the worker
    async with asyncio_timeout(1):
        await cancelled


def _frame(payload: bytes) -> bytes:
    return struct.pack("<I", len(payload)) + payload


async def test_isolated_worker_exits_unexpectedly(workers, app):
    async def worker(sock, *args):
        reader, writer = await asyncio.open_connection(sock=sock)
        writer.write(_frame(pickle.dumps(uart.Connected())))
        # Dies with a request outstanding
        await reader.readexactly(4)
        writer.close()
        await writer.wait_closed()

    workers.worker = worker
    gw = await uart.connect(app, **DEVICE)

    with pytest.raises(ConnectionResetError):
        async with asyncio_timeout(1):
            await gw.reset()

    assert len(app.connection_lost.mock_calls) == 1
    assert isinstance(app.connection_lost.mock_calls[0].args[0], ConnectionResetError)

    with pytest.raises(ConnectionResetError):
        await gw.send_data(b"data")

    async with asyncio_timeout(1):
        await gw.disconnect()


async def test_isolated_worker_exits_before_connecting(workers, app):
    async def worker(sock, *args):
        reader, writer = await asyncio.open_connection(sock=sock)
        writer.close()
        await writer.wait_closed()

    workers.worker = worker

    with pytest.raises(ConnectionResetError):
        await uart.connect(app, **DEVICE)


async def test_isolated_refuses_unlisted_class(workers, app):
    """A message naming a class outside the protocol's vocabulary is rejected."""

    async def worker(sock, *args):
        reader, writer = await asyncio.open_connection(sock=sock)
        writer.write(_frame(pickle.dumps(uart.Connected())))
        writer.write(_frame(pickle.dumps(uart.ConnectionLost(ValueError("no")))))
        await reader.read()
        writer.close()
        await writer.wait_closed()

    workers.worker = worker
    gw = await uart.connect(app, **DEVICE)

    with pytest.raises(pickle.UnpicklingError, match="ValueError"):
        async with asyncio_timeout(1):
            await gw.disconnect()


def test_raise_priority():
    with patch("bellows.uart.os.nice") as nice:
        uart._raise_priority()

    assert nice.mock_calls == [call(uart.WORKER_NICE)]


def test_raise_priority_not_permitted(caplog):
    with (
        patch("bellows.uart.os.nice", side_effect=PermissionError),
        caplog.at_level(logging.DEBUG, logger="bellows.uart"),
    ):
        uart._raise_priority()

    assert "Not permitted" in caplog.text


class FakeNcp(AshProtocol):
    """The NCP end of the link: ACKs data like the host side does, answers RST."""

    def __init__(self):
        super().__init__(MagicMock())
        self.transport = None

    def connection_made(self, transport):
        super().connection_made(transport)
        self.transport = transport

    def rst_frame_received(self, frame):
        super().rst_frame_received(frame)
        self.send_rstack()

    def send_rstack(self):
        frame = RStackFrame(version=2, reset_code=NcpResetCode.RESET_SOFTWARE)
        self.transport.write(frame.to_bytes() + bytes([Reserved.FLAG]))


@pytest.fixture
async def ncp():
    ncps = []

    def factory():
        ncps.append(FakeNcp())
        return ncps[-1]

    server = await asyncio.get_running_loop().create_server(factory, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    yield ncps, f"socket://127.0.0.1:{port}"

    server.close()


@pytest.fixture
async def real_gw(ncp, app, caplog):
    """A gateway in a real subprocess, always disconnected, even when the test fails."""
    ncps, path = ncp

    # The worker copies this level when it starts
    caplog.set_level(logging.DEBUG, logger="bellows.uart")

    gw = await uart.connect(app, path=path, baudrate=115200, flow_control=None)
    assert isinstance(gw, uart.IsolatedGateway)

    yield gw

    async with asyncio_timeout(1):
        await gw.disconnect()


async def test_process_roundtrip(real_gw, ncp, app, caplog):
    gw = real_gw
    ncps, _ = ncp
    frames = []
    app.frame_received.side_effect = frames.append

    threads = bellows_threads()
    assert len(threads) == 1
    assert threads[0].daemon is True

    async with asyncio_timeout(1):
        assert await gw.reset() is True
        await gw.send_data(b"\x01\x02\x03")
        await ncps[0].send_data(b"\xaa\xbb")

    assert ncps[0]._ezsp_protocol.data_received.mock_calls == [call(b"\x01\x02\x03")]
    assert frames == [b"\xaa\xbb"]

    # A cancelled wait is cancelled on the worker too: a second one would otherwise fail
    waiting = asyncio.ensure_future(gw.wait_for_startup_reset())
    await asyncio.sleep(0.1)
    waiting.cancel()

    with pytest.raises(asyncio.CancelledError):
        await waiting

    waiting = asyncio.ensure_future(gw.wait_for_startup_reset())
    await asyncio.sleep(0.1)
    ncps[0].send_rstack()

    async with asyncio_timeout(1):
        await waiting

    async with asyncio_timeout(1):
        await gw.disconnect()

    assert app.connection_lost.mock_calls == [call(None)]
    assert_no_threads()

    # The worker's log records arrive under their own logger names
    assert [r.message for r in caplog.records if r.name == "bellows.uart"] == [
        "Resetting ASH",
        "Received reset: <NcpResetCode.RESET_SOFTWARE: 11>",
        "Received reset: <NcpResetCode.RESET_SOFTWARE: 11>",
    ]


async def test_process_connect_failure(app):
    with pytest.raises(FileNotFoundError):
        await uart.connect(
            app, path="/nonexistent/serial/port", baudrate=115200, flow_control=None
        )

    assert_no_threads()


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
        appmock,
        path=path,
        baudrate=115200,
        flow_control=None,
        isolated=False,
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
        MagicMock(),
        path=path,
        baudrate=115200,
        flow_control=None,
        isolated=False,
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
    future = asyncio.get_running_loop().create_future()
    future.set_result(sentinel.result)
    gw._reset_future = future
    ret = await gw.reset()
    assert ret == sentinel.result
    assert len(gw._transport.write.mock_calls) == 0


async def test_disconnected(gw):
    gw._transport = None

    with pytest.raises(ConnectionResetError):
        await gw.send_data(b"data")

    with pytest.raises(ConnectionResetError):
        await gw.reset()

    with pytest.raises(ConnectionResetError):
        await gw.wait_for_startup_reset()


async def test_connection_lost_cancelled_startup_reset(gw):
    task = asyncio.create_task(gw.wait_for_startup_reset())
    await asyncio.sleep(0)

    # The future is cancelled synchronously, the task only resumes on a later step
    task.cancel()
    gw.connection_lost(RuntimeError())

    with pytest.raises(asyncio.CancelledError):
        await task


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
    gw = await uart.connect(app, **DEVICE, isolated=False)

    asyncio.get_running_loop().call_later(0.1, gw.connection_lost, ValueError())

    with pytest.raises(ValueError):
        await gw.reset()

    gw.close()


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


async def test_connect_esphome_hass_bypasses_isolation(monkeypatch):
    """esphome-hass:// bypasses IsolatedGateway even when isolated=True."""
    appmock = MagicMock()
    transport = MagicMock()
    kwargs_seen = {}
    protocols = []

    async def mockconnect(loop, protocol_factory, **kwargs):
        kwargs_seen.update(kwargs)
        protocol = protocol_factory()
        protocols.append(protocol)
        loop.call_soon(protocol.connection_made, transport)
        return transport, protocol

    monkeypatch.setattr(zigpy.serial, "create_serial_connection", mockconnect)
    monkeypatch.setattr(
        uart,
        "IsolatedGateway",
        MagicMock(side_effect=AssertionError("IsolatedGateway must not be used")),
    )

    gw = await uart.connect(
        appmock,
        path="esphome-hass://example.com:6053/?port_name=Zigbee",
        baudrate=115200,
        flow_control=None,
        isolated=True,
    )

    assert isinstance(gw, uart.Gateway)
    assert kwargs_seen.get("mode") == uart.ACKLESS_MODE
    assert len(protocols) == 1
    assert protocols[0].suppress_acks is True

    gw.close()


async def test_connect_esphome_tcp_uses_isolation():
    """Standard esphome:// URLs continue to use IsolatedGateway when isolated=True."""
    appmock = MagicMock()
    path = "esphome://example.com:6053/?port_name=Zigbee"

    with patch.object(
        uart.IsolatedGateway, "connect", new_callable=AsyncMock
    ) as mock_iso_connect:
        gw = await uart.connect(
            appmock,
            path=path,
            baudrate=115200,
            flow_control=None,
            isolated=True,
        )

    assert isinstance(gw, uart.IsolatedGateway)
    mock_iso_connect.assert_awaited_once_with(
        path=path, baudrate=115200, flow_control=None
    )


async def test_read_partial_header_raises():
    """A truncated 4-byte message header raises IncompleteReadError."""
    reader = asyncio.StreamReader()
    reader.feed_data(b"\x01\x02")
    reader.feed_eof()

    with pytest.raises(asyncio.IncompleteReadError):
        await uart._read(reader)


async def test_forwarding_handler():
    """_ForwardingHandler formats records and writes Log messages on the loop."""
    loop = asyncio.get_running_loop()
    written = []
    writer = MagicMock()
    writer.write.side_effect = written.append

    handler = uart._ForwardingHandler(loop, writer)
    record = logging.LogRecord(
        name="bellows.ash",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="hello %s",
        args=("world",),
        exc_info=None,
    )

    handler.emit(record)
    await asyncio.sleep(0)

    assert len(written) == 1
    payload = written[0]
    (length,) = struct.unpack("<I", payload[:4])
    msg = pickle.loads(payload[4 : 4 + length])
    assert isinstance(msg, uart.Log)
    assert msg.record.msg == "hello world"
    assert msg.record.args == ()


async def test_worker_unexpected_message():
    """_Worker.run raises TypeError on unknown messages."""
    reader = asyncio.StreamReader()
    writer = MagicMock()
    gateway = MagicMock()
    gateway.disconnect = AsyncMock()

    payload = pickle.dumps(uart.FrameReceived(data=b"x"))
    reader.feed_data(struct.pack("<I", len(payload)) + payload)
    reader.feed_eof()

    worker = uart._Worker(reader, writer)
    with (
        patch.object(uart, "_connect", AsyncMock(return_value=gateway)),
        pytest.raises(TypeError, match="Unexpected message"),
    ):
        await worker.run("/dev/serial", 115200, None)


async def test_isolated_gateway_unexpected_message():
    """IsolatedGateway._read_messages raises TypeError on unknown messages."""
    gw = uart.IsolatedGateway(MagicMock())
    reader = asyncio.StreamReader()
    payload = pickle.dumps(uart.SendData(id=1, data=b"x"))
    reader.feed_data(struct.pack("<I", len(payload)) + payload)
    reader.feed_eof()

    with pytest.raises(TypeError, match="Unexpected message"):
        await gw._read_messages(reader)

    assert gw._closed is True
    assert isinstance(gw._connected.exception(), ConnectionResetError)


async def test_run_worker_and_worker_main():
    """_run_worker configures logging and cleans up; _worker_main invokes it."""
    sock_a, sock_b = socket.socketpair()
    sock_a.setblocking(False)
    sock_b.setblocking(False)

    try:
        with patch.object(uart._Worker, "run", new_callable=AsyncMock) as mock_run:
            await uart._run_worker(
                sock_b,
                "/dev/serial",
                115200,
                None,
                (("bellows.uart", logging.DEBUG),),
            )
            mock_run.assert_awaited_once_with("/dev/serial", 115200, None)
    finally:
        sock_a.close()
        sock_b.close()

    # _worker_main ignores SIGINT, raises priority, and runs _run_worker via asyncio.run
    fake_sock = MagicMock()
    with (
        patch.object(uart.signal, "signal") as mock_signal,
        patch.object(uart, "_raise_priority") as mock_nice,
        patch.object(uart, "_run_worker", new_callable=MagicMock) as mock_coro,
        patch.object(uart.asyncio, "run") as mock_asyncio_run,
    ):
        uart._worker_main(fake_sock, "/dev/serial", 115200, None, ())
        mock_signal.assert_called_once_with(signal.SIGINT, signal.SIG_IGN)
        mock_nice.assert_called_once_with()
        mock_coro.assert_called_once_with(fake_sock, "/dev/serial", 115200, None, ())
        mock_asyncio_run.assert_called_once_with(mock_coro.return_value)


async def test_isolated_gateway_finish_logs_nonzero_exitcode(caplog):
    """_finish logs an error when the worker process exits with a non-zero code."""
    loop = asyncio.get_running_loop()
    gw = uart.IsolatedGateway(MagicMock())
    gw._worker_complete = loop.create_future()
    gw._worker_complete.set_result(None)
    gw._messages = loop.create_future()
    gw._messages.set_result(None)
    gw._writer = MagicMock()
    gw._process = MagicMock()
    gw._process.exitcode = 1

    with caplog.at_level(logging.ERROR, logger="bellows.uart"):
        await gw._finish()

    assert "Worker process exited with 1" in caplog.text
    assert gw._process is None


async def test_isolated_gateway_cancelled_request_race():
    """Reply or shutdown arriving on the same tick as cancellation does not crash."""
    loop = asyncio.get_running_loop()
    gw = uart.IsolatedGateway(MagicMock())
    gw._loop = loop
    gw._connected = loop.create_future()
    gw._connected.set_result(None)
    gw._writer = MagicMock()

    # Pre-cancelled futures in _requests for Done, Failed, and worker-exit cleanup
    cancelled_done = loop.create_future()
    cancelled_done.cancel()
    cancelled_failed = loop.create_future()
    cancelled_failed.cancel()
    cancelled_shutdown = loop.create_future()
    cancelled_shutdown.cancel()

    gw._requests[1] = cancelled_done
    gw._requests[2] = cancelled_failed
    gw._requests[3] = cancelled_shutdown

    reader = asyncio.StreamReader()
    for msg in (
        uart.Done(id=1, result=None),
        uart.Failed(id=2, exc=RuntimeError("boom")),
    ):
        payload = pickle.dumps(msg)
        reader.feed_data(struct.pack("<I", len(payload)) + payload)
    reader.feed_eof()

    await gw._read_messages(reader)
    assert gw._requests == {}

    # Cancellation after _read_messages already popped the request ID raises CancelledError, not KeyError
    gw2 = uart.IsolatedGateway(MagicMock())
    gw2._loop = loop
    gw2._writer = MagicMock()
    req_task = asyncio.create_task(gw2.send_data(b"hi"))
    await asyncio.sleep(0)
    gw2._requests.clear()
    req_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await req_task


@pytest.mark.parametrize(
    "read_exc",
    [
        ConnectionResetError("Connection reset by peer"),
        asyncio.IncompleteReadError(b"\x01\x02", 4),
    ],
)
async def test_isolated_worker_read_error_notifies_connection_lost(read_exc):
    """OSError / IncompleteReadError in _read_messages fails requests and notifies connection_lost."""
    loop = asyncio.get_running_loop()
    app = MagicMock()
    gw = uart.IsolatedGateway(app)
    gw._connected.set_result(None)
    gw._writer = MagicMock()

    pending = loop.create_future()
    gw._requests[1] = pending

    reader = MagicMock()
    reader.readexactly = AsyncMock(side_effect=read_exc)

    await gw._read_messages(reader)

    assert gw._closed is True
    assert gw._requests == {}
    assert isinstance(pending.exception(), ConnectionResetError)
    assert len(app.connection_lost.mock_calls) == 1
    assert isinstance(app.connection_lost.mock_calls[0].args[0], ConnectionResetError)


def test_raise_priority_unsupported(monkeypatch):
    """Missing os.nice (e.g. on Windows) is skipped cleanly."""
    monkeypatch.delattr(uart.os, "nice", raising=False)
    uart._raise_priority()


async def test_isolated_runtime_log_level_sync(workers, gateways, serial, app, caplog):
    """Runtime log level changes propagate to the worker and stale records are filtered."""
    ash_logger = logging.getLogger("bellows.ash")
    original_level = ash_logger.level
    ash_logger.setLevel(logging.WARNING)

    try:
        with patch.object(uart, "LOG_LEVEL_SYNC_INTERVAL", 0.01):
            gw = await uart.connect(app, **DEVICE)
            try:
                # Let one poll cycle run with unchanged levels, then change level
                await asyncio.sleep(0.03)
                applied = asyncio.get_running_loop().create_future()
                real_apply = uart._apply_log_levels

                def spy_apply(levels):
                    real_apply(levels)
                    if not applied.done():
                        applied.set_result(dict(levels))

                with patch.object(uart, "_apply_log_levels", side_effect=spy_apply):
                    ash_logger.setLevel(logging.DEBUG)
                    async with asyncio_timeout(1):
                        levels = await applied

                assert levels["bellows.ash"] == logging.DEBUG
            finally:
                await gw.disconnect()

        # Stale DEBUG records arriving after raising the level are dropped
        ash_logger.setLevel(logging.WARNING)
        gw2 = uart.IsolatedGateway(MagicMock())
        gw2._connected.set_result(None)
        gw2._writer = MagicMock()

        debug_record = logging.LogRecord(
            name="bellows.ash",
            level=logging.DEBUG,
            pathname=__file__,
            lineno=1,
            msg="stale debug",
            args=(),
            exc_info=None,
        )
        warn_record = logging.LogRecord(
            name="bellows.ash",
            level=logging.WARNING,
            pathname=__file__,
            lineno=1,
            msg="real warning",
            args=(),
            exc_info=None,
        )
        reader = asyncio.StreamReader()
        for record in (debug_record, warn_record):
            payload = uart._dumps(uart.Log(record))
            reader.feed_data(_frame(payload))
        reader.feed_eof()

        with caplog.at_level(logging.DEBUG, logger="bellows.ash"):
            ash_logger.setLevel(logging.WARNING)
            await gw2._read_messages(reader)

        ash_messages = [r.message for r in caplog.records if r.name == "bellows.ash"]
        assert "stale debug" not in ash_messages
        assert "real warning" in ash_messages
    finally:
        ash_logger.setLevel(original_level)


async def test_launch_worker_cancelled_during_start():
    """Cancelling connect() during process.start() waits, terminates, and cleans up."""
    started = threading.Event()
    release = threading.Event()

    fake_process = MagicMock()
    fake_process.exitcode = 0

    def blocking_start():
        started.set()
        release.wait(timeout=5)

    fake_process.start.side_effect = blocking_start

    fake_ctx = MagicMock()
    fake_ctx.Process.return_value = fake_process

    with patch.object(uart.multiprocessing, "get_context", return_value=fake_ctx):
        task = asyncio.create_task(uart.connect(MagicMock(), **DEVICE))
        await asyncio.get_running_loop().run_in_executor(None, started.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        release.set()

        with pytest.raises(asyncio.CancelledError):
            await task

    fake_process.terminate.assert_called_once_with()
    fake_process.join.assert_called_once_with()
    fake_process.close.assert_called_once_with()
    assert_no_threads()


async def test_launch_worker_start_failure():
    """An exception from process.start() closes the socket and propagates without terminate()."""
    fake_process = MagicMock()
    fake_process.start.side_effect = OSError("spawn failed")

    fake_ctx = MagicMock()
    fake_ctx.Process.return_value = fake_process

    with (
        patch.object(uart.multiprocessing, "get_context", return_value=fake_ctx),
        pytest.raises(OSError, match="spawn failed"),
    ):
        await uart.connect(MagicMock(), **DEVICE)

    fake_process.terminate.assert_not_called()


async def test_connect_cancelled_during_open_connection(workers):
    """Cancelling connect() during asyncio.open_connection still stops the worker cleanly."""
    real_open = asyncio.open_connection
    first_call = True

    async def failing_open(*args, **kwargs):
        nonlocal first_call
        if first_call:
            first_call = False
            raise asyncio.CancelledError
        return await real_open(*args, **kwargs)

    with (
        patch.object(uart.asyncio, "open_connection", side_effect=failing_open),
        pytest.raises(asyncio.CancelledError),
    ):
        await uart.connect(MagicMock(), **DEVICE)

    assert workers.tasks[0].done()


async def test_isolated_disconnect_cancelled_then_retried(workers, app):
    """Cancelling disconnect() shields _worker_complete and _messages so a retry succeeds."""
    loop = asyncio.get_running_loop()
    allow_exit = loop.create_future()

    async def worker(sock, *args):
        reader, writer = await asyncio.open_connection(sock=sock)
        writer.write(_frame(pickle.dumps(uart.Connected())))
        await reader.read()
        await allow_exit
        writer.close()
        await writer.wait_closed()

    workers.worker = worker
    gw = await uart.connect(app, **DEVICE)

    first = asyncio.create_task(gw.disconnect())
    await asyncio.sleep(0.05)
    first.cancel()

    with pytest.raises(asyncio.CancelledError):
        await first

    assert not gw._worker_complete.cancelled()
    assert not gw._messages.cancelled()

    allow_exit.set_result(None)
    async with asyncio_timeout(1):
        await gw.disconnect()

    assert workers.tasks[0].done()


async def test_isolated_gaierror_preserved(workers):
    """socket.gaierror crosses the worker boundary as socket.gaierror (OSError), not RuntimeError."""
    mockconnect = AsyncMock(
        side_effect=socket.gaierror(-2, "Name or service not known")
    )

    with (
        patch("zigpy.serial.create_serial_connection", mockconnect),
        pytest.raises(socket.gaierror, match="Name or service not known"),
    ):
        await uart.connect(MagicMock(), **DEVICE)

    assert workers.tasks[0].done()


async def test_isolated_worker_exits_before_log_sync_starts():
    """Worker dying on startup before _log_sync starts raises ConnectionResetError, not CancelledError."""
    loop = asyncio.get_running_loop()
    fake_process = MagicMock()
    fake_process.exitcode = 1
    worker_complete = loop.create_future()
    worker_complete.set_result(None)

    async def dead_worker(loop, sock, *args):
        sock.close()
        return fake_process, worker_complete

    with (
        patch.object(uart, "_launch_worker", side_effect=dead_worker),
        pytest.raises(ConnectionResetError, match="Worker exited before connecting"),
    ):
        await uart.connect(MagicMock(), **DEVICE)

    fake_process.close.assert_called_once_with()
