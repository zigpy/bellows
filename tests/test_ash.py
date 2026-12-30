from __future__ import annotations

import asyncio
from asyncio import timeout as asyncio_timeout
import gc
import logging
import random
from unittest.mock import MagicMock, call, patch
import weakref

import pytest

from bellows import ash
import bellows.types as t


class AshNcpProtocol(ash.AshProtocol):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.nak_state = False

    def frame_received(self, frame: ash.AshFrame) -> None:
        if self._ncp_reset_code is not None and not isinstance(frame, ash.RstFrame):
            ash._LOGGER.debug(
                "NCP in failure state %r, ignoring frame: %r",
                self._ncp_reset_code,
                frame,
            )
            self._write_frame(
                ash.ErrorFrame(version=2, reset_code=self._ncp_reset_code)
            )
            return

        if self.nak_state:
            asyncio.get_running_loop().call_later(
                2 * self._t_rx_ack,
                lambda: self._write_frame(
                    ash.NakFrame(res=0, ncp_ready=0, ack_num=self._rx_seq)
                ),
            )
            return

        super().frame_received(frame)

    def _enter_ncp_error_state(self, code: t.NcpResetCode | None) -> None:
        self._ncp_reset_code = code

        if code is None:
            self._ncp_state = ash.NcpState.CONNECTED
        else:
            self._ncp_state = ash.NcpState.FAILED

        ash._LOGGER.debug("Changing connectivity state: %r", self._ncp_state)
        ash._LOGGER.debug("Changing reset code: %r", self._ncp_reset_code)

        if self._ncp_state == ash.NcpState.FAILED:
            self._write_frame(
                ash.ErrorFrame(version=2, reset_code=self._ncp_reset_code)
            )

    def rst_frame_received(self, frame: ash.RstFrame) -> None:
        super().rst_frame_received(frame)

        self._tx_seq = 0
        self._rx_seq = 0
        self._change_ack_timeout(ash.T_RX_ACK_INIT)

        self._enter_ncp_error_state(None)
        self._write_frame(
            ash.RStackFrame(version=2, reset_code=t.NcpResetCode.RESET_SOFTWARE)
        )

    async def _send_data_frame(self, frame: ash.AshFrame) -> None:
        try:
            return await super()._send_data_frame(frame)
        except TimeoutError:
            self._enter_ncp_error_state(
                t.NcpResetCode.ERROR_EXCEEDED_MAXIMUM_ACK_TIMEOUT_COUNT
            )
            raise

    def send_reset(self) -> None:
        raise NotImplementedError()


class FakeTransport:
    def __init__(self, receiver) -> None:
        self.receiver = receiver
        self.paused: bool = False
        self.closing: bool = False

    def write(self, data: bytes) -> None:
        if not self.paused:
            self.receiver.data_received(data)

    def close(self) -> None:
        self.closing = True

    def is_closing(self) -> bool:
        return self.closing


class FakeTransportOneByteAtATime(FakeTransport):
    def write(self, data: bytes) -> None:
        for byte in data:
            super().write(bytes([byte]))


class FakeTransportRandomLoss(FakeTransport):
    loss_rate: float = 0.20

    def write(self, data: bytes) -> None:
        if random.random() < self.loss_rate:
            return

        super().write(data)


class FakeTransportWithDelays(FakeTransport):
    def write(self, data):
        asyncio.get_running_loop().call_later(0, super().write, data)


def test_ash_exception_repr() -> None:
    assert (
        repr(ash.NotAcked(ash.NakFrame(res=0, ncp_ready=0, ack_num=1)))
        == "<NotAcked(frame=NakFrame(res=0, ncp_ready=0, ack_num=1))>"
    )
    assert (
        repr(ash.NcpFailure(t.NcpResetCode.RESET_SOFTWARE))
        == "<NcpFailure(code=<NcpResetCode.RESET_SOFTWARE: 11>)>"
    )


@pytest.mark.parametrize(
    "frame",
    [
        ash.RstFrame(),
        ash.AckFrame(res=0, ncp_ready=0, ack_num=1),
        ash.NakFrame(res=0, ncp_ready=0, ack_num=1),
        ash.RStackFrame(version=2, reset_code=t.NcpResetCode.RESET_SOFTWARE),
        ash.ErrorFrame(version=2, reset_code=t.NcpResetCode.RESET_SOFTWARE),
        ash.DataFrame(frm_num=0, re_tx=False, ack_num=1, ezsp_frame=b"test"),
    ],
)
def test_parse_frame(frame: ash.AshFrame) -> None:
    assert ash.parse_frame(frame.to_bytes()) == frame


def test_parse_frame_failure() -> None:
    with pytest.raises(ash.ParsingError):
        ash.parse_frame(b"test")


def test_ash_protocol_event_propagation() -> None:
    ezsp = MagicMock()
    protocol = ash.AshProtocol(ezsp)

    err = RuntimeError("test")
    protocol.connection_lost(err)
    assert ezsp.connection_lost.mock_calls == [call(err)]

    protocol.eof_received()
    assert ezsp.eof_received.mock_calls == [call()]


def test_stuffing():
    assert ash.AshProtocol._stuff_bytes(b"\x7E") == b"\x7D\x5E"
    assert ash.AshProtocol._stuff_bytes(b"\x11") == b"\x7D\x31"
    assert ash.AshProtocol._stuff_bytes(b"\x13") == b"\x7D\x33"
    assert ash.AshProtocol._stuff_bytes(b"\x18") == b"\x7D\x38"
    assert ash.AshProtocol._stuff_bytes(b"\x1A") == b"\x7D\x3A"
    assert ash.AshProtocol._stuff_bytes(b"\x7D") == b"\x7D\x5D"

    assert ash.AshProtocol._unstuff_bytes(b"\x7D\x5E") == b"\x7E"
    assert ash.AshProtocol._unstuff_bytes(b"\x7D\x31") == b"\x11"
    assert ash.AshProtocol._unstuff_bytes(b"\x7D\x33") == b"\x13"
    assert ash.AshProtocol._unstuff_bytes(b"\x7D\x38") == b"\x18"
    assert ash.AshProtocol._unstuff_bytes(b"\x7D\x3A") == b"\x1A"
    assert ash.AshProtocol._unstuff_bytes(b"\x7D\x5D") == b"\x7D"

    assert ash.AshProtocol._stuff_bytes(b"\x7F") == b"\x7F"
    assert ash.AshProtocol._unstuff_bytes(b"\x7F") == b"\x7F"

    with pytest.raises(ash.ParsingError):
        # AB is not a sequence of bytes that can be unescaped
        assert ash.AshProtocol._unstuff_bytes(b"\x7D\xAB")

    # The escaped byte is a newline
    with pytest.raises(ash.ParsingError):
        ash.AshProtocol._unstuff_bytes(b"\x7D\x0A")

    # An escape byte at the very end escapes nothing
    assert ash.AshProtocol._unstuff_bytes(b"\x01\x7D") == b"\x01"


def test_pseudo_random_data_sequence():
    assert ash.PSEUDO_RANDOM_DATA_SEQUENCE.startswith(b"\x42\x21\xA8\x54\x2A")


def test_frame_parsing_errors():
    with pytest.raises(ash.ParsingError, match=r"Frame is too short:"):
        assert ash.RstFrame.from_bytes(b"\xC0\x38")

    with pytest.raises(ash.ParsingError, match=r"Invalid CRC bytes in frame"):
        assert ash.RstFrame.from_bytes(b"\xC0\xAB\xCD")


def test_data_frame_payload_too_long():
    seq_len = len(ash.PSEUDO_RANDOM_DATA_SEQUENCE)

    # A payload of exactly the sequence length still parses.
    ash.DataFrame.from_bytes(ash.AshFrame.append_crc(bytes([0x00]) + bytes(seq_len)))

    # One byte longer must raise ParsingError, not an uncaught AssertionError.
    too_long = ash.AshFrame.append_crc(bytes([0x00]) + bytes(seq_len + 1))
    with pytest.raises(ash.ParsingError, match=r"too long"):
        ash.DataFrame.from_bytes(too_long)


def test_rst_frame():
    assert ash.RstFrame() == ash.RstFrame()
    assert ash.RstFrame().to_bytes() == b"\xC0\x38\xBC"
    assert ash.RstFrame.from_bytes(b"\xC0\x38\xBC") == ash.RstFrame()
    assert str(ash.RstFrame()) == "RstFrame()"

    with pytest.raises(ash.ParsingError, match=r"Invalid data for RST frame:"):
        ash.RstFrame.from_bytes(ash.AshFrame.append_crc(b"\xC0\xAB"))


def test_rstack_frame():
    frm = ash.RStackFrame(version=2, reset_code=t.NcpResetCode.RESET_SOFTWARE)

    assert frm.to_bytes() == b"\xc1\x02\x0b\x0a\x52"
    assert ash.RStackFrame.from_bytes(frm.to_bytes()) == frm
    assert (
        str(frm)
        == "RStackFrame(version=2, reset_code=<NcpResetCode.RESET_SOFTWARE: 11>)"
    )

    with pytest.raises(
        ash.ParsingError, match=r"Invalid data length for RSTACK frame:"
    ):
        # Adding \xAB in the middle of the frame makes it invalid
        ash.RStackFrame.from_bytes(ash.AshFrame.append_crc(b"\xc1\x02\xab\x0b"))

    with pytest.raises(ash.ParsingError, match=r"Invalid version for RSTACK frame:"):
        # Version 3 is unknown
        ash.RStackFrame.from_bytes(ash.AshFrame.append_crc(b"\xc1\x03\x0b"))


def test_cancel_byte():
    ezsp = MagicMock()
    protocol = ash.AshProtocol(ezsp)
    protocol.frame_received = MagicMock(wraps=protocol.frame_received)

    protocol.data_received(bytes.fromhex("ddf9ff"))
    protocol.data_received(bytes.fromhex("1ac1020b0a527e"))  # starts with a CANCEL byte

    # We still parse out the RSTACK frame
    assert protocol.frame_received.mock_calls == [
        call(ash.RStackFrame(version=2, reset_code=t.NcpResetCode.RESET_SOFTWARE))
    ]
    assert not protocol._buffer

    # Parse byte-by-byte
    protocol.frame_received.reset_mock()

    for byte in bytes.fromhex("ddf9ff 1ac1020b0a527e"):
        protocol.data_received(bytes([byte]))

    # We still parse out the RSTACK frame
    assert protocol.frame_received.mock_calls == [
        call(ash.RStackFrame(version=2, reset_code=t.NcpResetCode.RESET_SOFTWARE))
    ]
    assert not protocol._buffer


def test_substitute_byte():
    ezsp = MagicMock()
    protocol = ash.AshProtocol(ezsp)
    protocol.frame_received = MagicMock(wraps=protocol.frame_received)

    protocol.data_received(bytes.fromhex("c0        38bc 7e"))  # RST frame
    assert protocol.frame_received.mock_calls == [call(ash.RstFrame())]
    protocol.data_received(bytes.fromhex("c0 18     38bc 7e"))  # RST frame + SUBSTITUTE
    assert protocol.frame_received.mock_calls == [call(ash.RstFrame())]  # ignored!
    protocol.data_received(bytes.fromhex("c1 020b   0a52 7e"))  # RSTACK frame
    assert protocol.frame_received.mock_calls == [
        call(ash.RstFrame()),
        call(ash.RStackFrame(version=2, reset_code=t.NcpResetCode.RESET_SOFTWARE)),
    ]

    assert not protocol._buffer


def test_xon_xoff_bytes():
    ezsp = MagicMock()
    protocol = ash.AshProtocol(ezsp)
    protocol.frame_received = MagicMock(wraps=protocol.frame_received)

    protocol.data_received(bytes.fromhex("c0 11 38bc 13 7e"))  # RST frame + XON + XOFF
    assert protocol.frame_received.mock_calls == [call(ash.RstFrame())]


def test_multiple_eof():
    ezsp = MagicMock()
    protocol = ash.AshProtocol(ezsp)
    protocol.frame_received = MagicMock(wraps=protocol.frame_received)

    protocol.data_received(bytes.fromhex("c0 38bc 7e 7e 7e"))  # RST frame
    assert protocol.frame_received.mock_calls == [call(ash.RstFrame())]


def test_discarding():
    ezsp = MagicMock()
    protocol = ash.AshProtocol(ezsp)
    protocol.frame_received = MagicMock(wraps=protocol.frame_received)

    # RST frame with embedded SUBSTITUTE
    protocol.data_received(bytes.fromhex("c0 18 38bc"))

    # Garbage: still ignored
    protocol.data_received(bytes.fromhex("aa bb cc dd ee ff"))

    # Frame boundary: we now will handle data
    protocol.data_received(bytes.fromhex("7e"))

    # Normal RST frame
    protocol.data_received(bytes.fromhex("c0    38bc 7e 7e 7e"))
    assert protocol.frame_received.mock_calls == [call(ash.RstFrame())]


def test_buffer_growth():
    ezsp = MagicMock()
    protocol = ash.AshProtocol(ezsp)

    # Receive a lot of bogus data
    for i in range(1000):
        protocol.data_received(b"\xEE" * 100)

    # Make sure our internal buffer doesn't blow up
    assert len(protocol._buffer) == ash.MAX_BUFFER_SIZE


async def test_sequence():
    loop = asyncio.get_running_loop()
    ezsp = MagicMock()
    transport = MagicMock()
    transport.is_closing.return_value = False

    protocol = ash.AshProtocol(ezsp)
    protocol._write_frame = MagicMock(wraps=protocol._write_frame)
    protocol.connection_made(transport)

    # Normal send/receive
    loop.call_later(
        0,
        protocol.frame_received,
        ash.DataFrame(frm_num=0, re_tx=False, ack_num=1, ezsp_frame=b"rx 1"),
    )
    await protocol.send_data(b"tx 1")
    assert protocol._write_frame.mock_calls[-1] == call(
        ash.AckFrame(res=0, ncp_ready=0, ack_num=1)
    )

    assert protocol._rx_seq == 1
    assert protocol._tx_seq == 1
    assert ezsp.data_received.mock_calls == [call(b"rx 1")]

    # Skip ACK 2: we are out of sync!
    protocol.frame_received(
        ash.DataFrame(frm_num=2, re_tx=False, ack_num=1, ezsp_frame=b"out of sequence")
    )

    # We NAK it, it is out of sequence!
    assert protocol._write_frame.mock_calls[-1] == call(
        ash.NakFrame(res=0, ncp_ready=0, ack_num=1)
    )

    # Sequence numbers remain intact
    assert protocol._rx_seq == 1
    assert protocol._tx_seq == 1

    # Re-sync properly
    protocol.frame_received(
        ash.DataFrame(frm_num=1, re_tx=False, ack_num=1, ezsp_frame=b"rx 2")
    )

    assert ezsp.data_received.mock_calls == [call(b"rx 1"), call(b"rx 2")]

    # Trigger an error
    loop.call_later(
        0,
        protocol.frame_received,
        ash.ErrorFrame(version=2, reset_code=t.NcpResetCode.RESET_SOFTWARE),
    )

    with pytest.raises(ash.NcpFailure):
        await protocol.send_data(b"tx 2")


async def test_frame_parsing_failure_recovery(caplog) -> None:
    ezsp = MagicMock()
    protocol = ash.AshProtocol(ezsp)
    protocol.frame_received = MagicMock(spec_set=protocol.frame_received)

    protocol.data_received(
        ash.DataFrame(frm_num=0, re_tx=0, ack_num=0, ezsp_frame=b"frame 1").to_bytes()
        + bytes([ash.Reserved.FLAG])
    )

    with caplog.at_level(logging.DEBUG):
        protocol.data_received(
            ash.AshFrame.append_crc(b"\xFESome unknown frame")
            + bytes([ash.Reserved.FLAG])
        )

    assert "Some unknown frame" in caplog.text

    protocol.data_received(
        ash.DataFrame(frm_num=1, re_tx=0, ack_num=0, ezsp_frame=b"frame 2").to_bytes()
        + bytes([ash.Reserved.FLAG])
    )

    assert protocol.frame_received.mock_calls == [
        call(ash.DataFrame(frm_num=0, re_tx=0, ack_num=0, ezsp_frame=b"frame 1")),
        call(ash.DataFrame(frm_num=1, re_tx=0, ack_num=0, ezsp_frame=b"frame 2")),
    ]


async def test_ash_protocol_startup(caplog):
    """Simple EZSP startup: reset, version(4), then version(8)."""

    # We have branching dependent on `_LOGGER.isEnabledFor` so test it here
    caplog.set_level(logging.DEBUG)

    loop = asyncio.get_running_loop()

    ezsp = MagicMock()
    transport = MagicMock()
    transport.is_closing.return_value = False

    protocol = ash.AshProtocol(ezsp)
    protocol._write_frame = MagicMock(wraps=protocol._write_frame)
    protocol.connection_made(transport)

    assert ezsp.connection_made.mock_calls == [call(protocol)]

    assert protocol._rx_seq == 0
    assert protocol._tx_seq == 0

    # ASH reset
    protocol.send_reset()
    loop.call_later(
        0,
        protocol.frame_received,
        ash.RStackFrame(version=2, reset_code=t.NcpResetCode.RESET_SOFTWARE),
    )

    await asyncio.sleep(0.01)

    assert ezsp.reset_received.mock_calls == [call(t.NcpResetCode.RESET_SOFTWARE)]
    assert protocol._write_frame.mock_calls == [
        call(ash.RstFrame(), prefix=32 * (ash.Reserved.CANCEL,))
    ]

    protocol._write_frame.reset_mock()

    # EZSP version(4)
    loop.call_later(
        0,
        protocol.frame_received,
        ash.DataFrame(
            frm_num=0, re_tx=False, ack_num=1, ezsp_frame=b"\x00\x80\x00\x08\x02\x80g"
        ),
    )
    await protocol.send_data(b"\x00\x00\x00\x04")
    assert protocol._write_frame.mock_calls == [
        call(
            ash.DataFrame(
                frm_num=0, re_tx=False, ack_num=0, ezsp_frame=b"\x00\x00\x00\x04"
            )
        ),
        call(ash.AckFrame(res=0, ncp_ready=0, ack_num=1)),
    ]

    protocol._write_frame.reset_mock()

    # EZSP version(8)
    loop.call_later(
        0,
        protocol.frame_received,
        ash.DataFrame(
            frm_num=1,
            re_tx=False,
            ack_num=2,
            ezsp_frame=b"\x00\x80\x01\x00\x00\x08\x02\x80g",
        ),
    )
    await protocol.send_data(b"\x00\x00\x01\x00\x00\x08")
    assert protocol._write_frame.mock_calls == [
        call(
            ash.DataFrame(
                frm_num=1,
                re_tx=False,
                ack_num=1,
                ezsp_frame=b"\x00\x00\x01\x00\x00\x08",
            )
        ),
        call(ash.AckFrame(res=0, ncp_ready=0, ack_num=2)),
    ]


@patch("bellows.ash.T_RX_ACK_INIT", ash.T_RX_ACK_INIT / 1000)
@patch("bellows.ash.T_RX_ACK_MIN", ash.T_RX_ACK_MIN / 1000)
@patch("bellows.ash.T_RX_ACK_MAX", ash.T_RX_ACK_MAX / 1000)
@pytest.mark.parametrize(
    "transport_cls",
    [
        FakeTransport,
        FakeTransportOneByteAtATime,
        FakeTransportRandomLoss,
        FakeTransportWithDelays,
    ],
)
async def test_ash_end_to_end(transport_cls: type[FakeTransport]) -> None:
    random.seed(2)

    host_ezsp = MagicMock()
    ncp_ezsp = MagicMock()

    host = ash.AshProtocol(host_ezsp)
    ncp = AshNcpProtocol(ncp_ezsp)

    host_transport = transport_cls(ncp)
    ncp_transport = transport_cls(host)

    host.connection_made(host_transport)
    ncp.connection_made(ncp_transport)

    # Ping pong works
    await asyncio.gather(
        host.send_data(b"Hello 1!"),
        host.send_data(b"Hello 2!"),
    )
    assert ncp_ezsp.data_received.mock_calls == [call(b"Hello 1!"), call(b"Hello 2!")]

    await ncp.send_data(b"World!")
    assert host_ezsp.data_received.mock_calls == [call(b"World!")]

    ncp_ezsp.data_received.reset_mock()
    host_ezsp.data_received.reset_mock()

    # Let's pause the ncp so it can't ACK
    with patch.object(ncp_transport, "paused", True):
        send_task = asyncio.create_task(host.send_data(b"delayed"))
        await asyncio.sleep(host._t_rx_ack * 2)

    # It'll still succeed
    await send_task

    assert ncp_ezsp.data_received.mock_calls == [call(b"delayed")]

    ncp_ezsp.data_received.reset_mock()
    host_ezsp.data_received.reset_mock()

    # Let's let a request fail due to a connectivity issue. The link stays down until
    # every retry has timed out, however long that takes on a loaded machine.
    with patch.object(ncp_transport, "paused", True):
        with pytest.raises(TimeoutError):
            await host.send_data(b"host failure")

    ncp_ezsp.data_received.reset_mock()
    host_ezsp.data_received.reset_mock()

    # Simulate OOM on the NCP and send NAKs for a bit
    with patch.object(ncp, "nak_state", True):
        send_task = asyncio.create_task(host.send_data(b"ncp NAKing"))
        await asyncio.sleep(host._t_rx_ack)

    # The NCP is in a failed state, we can't send it
    with pytest.raises(ash.NcpFailure):
        await send_task

    ncp_ezsp.data_received.reset_mock()
    host_ezsp.data_received.reset_mock()

    # When the NCP fails to receive a reply, it enters a failed state
    assert host._ncp_reset_code is None
    assert ncp._ncp_reset_code is None

    with patch.object(host_transport, "paused", True):
        with pytest.raises(TimeoutError):
            await ncp.send_data(b"ncp failure")

    assert (
        host._ncp_reset_code is t.NcpResetCode.ERROR_EXCEEDED_MAXIMUM_ACK_TIMEOUT_COUNT
    )
    assert (
        ncp._ncp_reset_code is t.NcpResetCode.ERROR_EXCEEDED_MAXIMUM_ACK_TIMEOUT_COUNT
    )

    ncp_ezsp.data_received.reset_mock()
    host_ezsp.data_received.reset_mock()

    # All communication attempts with it will fail until it is reset
    with pytest.raises(ash.NcpFailure):
        await host.send_data(b"test")

    host.send_reset()

    async with asyncio_timeout(1):
        while host._ncp_state is not ash.NcpState.CONNECTED:
            await asyncio.sleep(0)

    await host.send_data(b"test")

    # Trigger a failure caused by excessive NAKs. The host's ACK timeout is kept far
    # above the NCP's NAK delay and no frames are lost, so every attempt ends in a NAK
    # and never in a timeout.
    ncp._t_rx_ack = ash.T_RX_ACK_INIT / 1000
    host._t_rx_ack = 5.0

    with (
        patch("bellows.ash.T_RX_ACK_MAX", host._t_rx_ack),
        patch.object(FakeTransportRandomLoss, "loss_rate", 0.0),
        patch.object(ncp, "nak_state", True),
    ):
        with pytest.raises(ash.NotAcked):
            await host.send_data(b"ncp NAKing until failure")


async def test_rstack_cancels_pending_frames() -> None:
    """Test that RSTACK frame cancels pending data frames."""
    host_ezsp = MagicMock()
    ncp_ezsp = MagicMock()

    host = ash.AshProtocol(host_ezsp)
    ncp = AshNcpProtocol(ncp_ezsp)

    host_transport = FakeTransport(ncp)
    ncp_transport = FakeTransport(host)

    host.connection_made(host_transport)
    ncp.connection_made(ncp_transport)

    # Pause the NCP transport so ACKs can't be sent back, creating a pending frame
    ncp_transport.paused = True

    # Start sending data without awaiting - this will create a pending frame
    send_task = asyncio.create_task(host.send_data(b"test data"))

    # Give task time to start and create the pending frame
    await asyncio.sleep(0.1)

    # Verify we have a pending frame
    assert len(host._pending_data_frames) == 1

    # Trigger RSTACK frame to cancel the pending frame
    rstack = ash.RStackFrame(version=2, reset_code=t.NcpResetCode.RESET_POWER_ON)
    host.rstack_frame_received(rstack)

    # Verify task was cancelled with NcpFailure containing the reset code
    with pytest.raises(ash.NcpFailure) as exc_info:
        await send_task

    assert exc_info.value.code == t.NcpResetCode.RESET_POWER_ON


async def test_connection_lost_releases_protocol() -> None:
    """Test that a connection lost with a frame in flight does not leak the protocol."""

    async def lose_connection() -> weakref.ref[ash.AshProtocol]:
        transport = MagicMock()
        transport.is_closing.return_value = False

        protocol = ash.AshProtocol(MagicMock())
        protocol.connection_made(transport)
        protocol._ncp_state = ash.NcpState.CONNECTED

        task = asyncio.create_task(protocol.send_data(b"test"))
        async with asyncio_timeout(1):
            while not protocol._pending_data_frames:
                await asyncio.sleep(0)

        protocol.connection_lost(None)

        with pytest.raises(RuntimeError, match="Connection has been closed"):
            await task

        return weakref.ref(protocol)

    refs = [await lose_connection() for _ in range(3)]
    await asyncio.sleep(0)
    gc.collect()

    assert [ref() for ref in refs] == [None, None, None]


async def test_reject_condition_prevents_nak_amplification(caplog) -> None:
    """Test that reject condition prevents NAK amplification on repeated errors."""
    caplog.set_level(logging.DEBUG)

    ezsp = MagicMock()
    protocol = ash.AshProtocol(ezsp)
    transport = MagicMock()
    transport.is_closing.return_value = False
    protocol.connection_made(transport)

    # Start connected
    protocol._ncp_state = ash.NcpState.CONNECTED

    # Send first bad DATA frame with invalid CRC (control byte 0x00 = DATA frame)
    bad_frame_1 = b"\x00Some bad data\xDE\xAD"  # Invalid CRC
    protocol.data_received(bad_frame_1 + bytes([ash.Reserved.FLAG]))

    # Should enter reject condition and send one NAK
    assert "Entering reject condition" in caplog.text
    nak_calls = [
        c
        for c in transport.write.mock_calls
        if c.args and (c.args[0][0] & ash.NakFrame.MASK) == ash.NakFrame.MASK_VALUE
    ]
    assert len(nak_calls) == 1

    caplog.clear()
    transport.write.reset_mock()

    # Send second bad DATA frame with invalid CRC
    bad_frame_2 = b"\x00More bad data\xBE\xEF"  # Invalid CRC
    protocol.data_received(bad_frame_2 + bytes([ash.Reserved.FLAG]))

    # Should suppress NAK due to reject condition
    assert "Already in reject condition" in caplog.text
    assert len(transport.write.mock_calls) == 0

    caplog.clear()

    # Send third bad DATA frame with invalid CRC
    bad_frame_3 = b"\x00Even more bad data\xCA\xFE"  # Invalid CRC
    protocol.data_received(bad_frame_3 + bytes([ash.Reserved.FLAG]))

    # Still suppressing
    assert "Already in reject condition" in caplog.text
    assert len(transport.write.mock_calls) == 0

    caplog.clear()

    # Send valid in-sequence DATA frame to clear reject condition
    protocol._rx_seq = 0
    good_frame = ash.DataFrame(frm_num=0, re_tx=0, ack_num=0, ezsp_frame=b"good")
    protocol.data_received(good_frame.to_bytes() + bytes([ash.Reserved.FLAG]))

    # Should clear reject condition and send ACK
    assert "Clearing reject condition" in caplog.text
    assert protocol._in_reject_condition is False

    caplog.clear()
    transport.write.reset_mock()

    # Now another bad frame should trigger reject condition again
    bad_frame_4 = b"\x00Bad again\xFA\xDE"  # Invalid CRC
    protocol.data_received(bad_frame_4 + bytes([ash.Reserved.FLAG]))

    # Should enter reject condition again and send NAK
    assert "Entering reject condition" in caplog.text
    nak_calls = [
        c
        for c in transport.write.mock_calls
        if c.args and (c.args[0][0] & ash.NakFrame.MASK) == ash.NakFrame.MASK_VALUE
    ]
    assert len(nak_calls) == 1


async def test_reject_condition_out_of_sequence_frames(caplog) -> None:
    """Test that reject condition prevents NAK amplification on out-of-sequence frames."""
    caplog.set_level(logging.DEBUG)

    ezsp = MagicMock()
    protocol = ash.AshProtocol(ezsp)
    transport = MagicMock()
    transport.is_closing.return_value = False
    protocol.connection_made(transport)

    protocol._ncp_state = ash.NcpState.CONNECTED
    protocol._rx_seq = 3  # Expecting frame 3

    # Send out-of-sequence frame 4 (not retransmitted)
    frame_4 = ash.DataFrame(frm_num=4, re_tx=0, ack_num=0, ezsp_frame=b"frame 4")
    protocol.data_received(frame_4.to_bytes() + bytes([ash.Reserved.FLAG]))

    # Should enter reject condition and send NAK
    assert "Entering reject condition" in caplog.text
    assert protocol._in_reject_condition is True
    nak_calls = [
        c
        for c in transport.write.mock_calls
        if c.args and (c.args[0][0] & ash.NakFrame.MASK) == ash.NakFrame.MASK_VALUE
    ]
    assert len(nak_calls) == 1

    caplog.clear()
    transport.write.reset_mock()

    # Send another out-of-sequence frame 5
    frame_5 = ash.DataFrame(frm_num=5, re_tx=0, ack_num=0, ezsp_frame=b"frame 5")
    protocol.data_received(frame_5.to_bytes() + bytes([ash.Reserved.FLAG]))

    # Should suppress NAK due to reject condition
    assert "Already in reject condition" in caplog.text
    assert len(transport.write.mock_calls) == 0

    # Send another out-of-sequence frame 6
    frame_6 = ash.DataFrame(frm_num=6, re_tx=0, ack_num=0, ezsp_frame=b"frame 6")
    protocol.data_received(frame_6.to_bytes() + bytes([ash.Reserved.FLAG]))

    # Still suppressing
    assert len(transport.write.mock_calls) == 0

    caplog.clear()

    # Finally send the expected frame 3
    frame_3 = ash.DataFrame(frm_num=3, re_tx=0, ack_num=0, ezsp_frame=b"frame 3")
    protocol.data_received(frame_3.to_bytes() + bytes([ash.Reserved.FLAG]))

    # Should clear reject condition
    assert "Clearing reject condition" in caplog.text
    assert protocol._in_reject_condition is False


async def test_reject_condition_retransmitted_frames_always_acked() -> None:
    """Test that retransmitted out-of-sequence frames are ACKed without entering reject."""
    ezsp = MagicMock()
    protocol = ash.AshProtocol(ezsp)
    transport = MagicMock()
    transport.is_closing.return_value = False
    protocol.connection_made(transport)

    protocol._ncp_state = ash.NcpState.CONNECTED
    protocol._rx_seq = 3  # Expecting frame 3

    # Send out-of-sequence retransmitted frame (re_tx=1)
    retx_frame = ash.DataFrame(frm_num=4, re_tx=1, ack_num=0, ezsp_frame=b"retx")
    protocol.data_received(retx_frame.to_bytes() + bytes([ash.Reserved.FLAG]))

    # Should send ACK, not NAK, and not enter reject condition
    assert protocol._in_reject_condition is False
    ack_calls = [
        c
        for c in transport.write.mock_calls
        if c.args and (c.args[0][0] & ash.AckFrame.MASK) == ash.AckFrame.MASK_VALUE
    ]
    assert len(ack_calls) >= 1


async def test_reject_condition_firmware_amplification_bug() -> None:
    """Test reject condition prevents OpenThread RCP amplification."""
    ezsp = MagicMock()
    protocol = ash.AshProtocol(ezsp)
    transport = MagicMock()
    transport.is_closing.return_value = False
    protocol.connection_made(transport)

    protocol._ncp_state = ash.NcpState.CONNECTED

    # Simulate firmware sending garbage that happens to end with ~
    protocol.data_received(b"\x00\x06p1A A0 54 1A]\n\x07K~")

    # ASH enters reject condition and sends a NAK
    assert len(transport.write.mock_calls) == 1

    transport.write.reset_mock()

    # Firmware responds to the NAK with yet another corrupt frame
    protocol.data_received(b"\x00\x06pFraming error 6: [\xca\xfd~")

    # We no longer reply, as we are in a reject condition
    assert len(transport.write.mock_calls) == 0

    # Firmware sends yet another corrupt response
    protocol.data_received(b"\x00\x06p1A A0 54 1A]\n\x07K~")

    # Still suppressing - no amplification
    assert len(transport.write.mock_calls) == 0


@pytest.mark.parametrize("suppress_acks", [False, True])
async def test_suppress_acks_still_naks(suppress_acks: bool) -> None:
    """ACKs can be suppressed but NAKs must always be sent."""
    ezsp = MagicMock()
    protocol = ash.AshProtocol(ezsp, suppress_acks=suppress_acks)
    transport = MagicMock()
    transport.is_closing.return_value = False
    protocol.connection_made(transport)
    protocol._write_frame = MagicMock(wraps=protocol._write_frame)

    # An in-sequence DATA frame is passed up but only ACKed if ACKs are not suppressed
    good_frame = ash.DataFrame(frm_num=0, re_tx=0, ack_num=0, ezsp_frame=b"good")
    protocol.data_received(good_frame.to_bytes() + bytes([ash.Reserved.FLAG]))

    assert ezsp.data_received.mock_calls == [call(b"good")]

    if suppress_acks:
        assert protocol._write_frame.mock_calls == []
    else:
        assert protocol._write_frame.mock_calls == [
            call(ash.AckFrame(res=0, ncp_ready=0, ack_num=1))
        ]

    protocol._write_frame.reset_mock()

    # A retransmitted out-of-sequence frame is ACKed under the same rules
    retx_frame = ash.DataFrame(frm_num=4, re_tx=1, ack_num=0, ezsp_frame=b"retx")
    protocol.data_received(retx_frame.to_bytes() + bytes([ash.Reserved.FLAG]))

    if suppress_acks:
        assert protocol._write_frame.mock_calls == []
    else:
        assert protocol._write_frame.mock_calls == [
            call(ash.AckFrame(res=0, ncp_ready=0, ack_num=1))
        ]

    protocol._write_frame.reset_mock()

    # But a NAK is sent for an out-of-sequence frame, even with ACKs suppressed
    bad_frame = ash.DataFrame(frm_num=4, re_tx=0, ack_num=0, ezsp_frame=b"bad")
    protocol.data_received(bad_frame.to_bytes() + bytes([ash.Reserved.FLAG]))

    assert protocol._in_reject_condition is True
    assert protocol._write_frame.mock_calls == [
        call(ash.NakFrame(res=0, ncp_ready=0, ack_num=1))
    ]


def test_ncp_failure_comparison() -> None:
    exc1 = ash.NcpFailure(code=t.NcpResetCode.ERROR_EXCEEDED_MAXIMUM_ACK_TIMEOUT_COUNT)
    exc2 = ash.NcpFailure(code=t.NcpResetCode.RESET_POWER_ON)

    assert exc1 == exc1
    assert exc1 != exc2
    assert exc2 != t.NcpResetCode.RESET_POWER_ON


def _stuffed(frame: ash.AshFrame) -> bytes:
    return bytes(ash.AshProtocol._stuff_bytes(frame.to_bytes())) + bytes(
        [ash.Reserved.FLAG]
    )


@pytest.mark.parametrize(
    ("chunk", "nak_expected"),
    [
        # A DATA frame with an invalid escape sequence, after a valid ACK frame
        (
            _stuffed(ash.AckFrame(res=0, ncp_ready=0, ack_num=0))
            + b"\x00\x01\x02\x7d\xab\x03\x04\x7e",
            True,
        ),
        # The same, with the DATA frame's control byte (0x11) itself escaped
        (
            _stuffed(ash.AckFrame(res=0, ncp_ready=0, ack_num=0))
            + b"\x7d\x31\x01\x02\x7d\xab\x03\x04\x7e",
            True,
        ),
        # An ACK frame with an invalid escape sequence, after a valid DATA frame
        (
            _stuffed(ash.DataFrame(frm_num=0, re_tx=0, ack_num=0, ezsp_frame=b"hi"))
            + b"\x81\x7d\xab\x00\x7e",
            False,
        ),
        # A lone escape byte carries no control byte
        (b"\x7d\x7e", False),
    ],
    ids=["data-after-ack", "escaped-control", "ack-after-data", "lone-escape"],
)
def test_unstuffing_error_rejects_by_own_frame_type(
    chunk: bytes, nak_expected: bool
) -> None:
    """The NAK decision for a frame that fails to unstuff uses that frame's type."""
    ezsp = MagicMock()
    protocol = ash.AshProtocol(ezsp)
    transport = MagicMock()
    transport.is_closing.return_value = False
    protocol.connection_made(transport)
    protocol._write_frame = MagicMock(wraps=protocol._write_frame)

    protocol.data_received(chunk)

    naks = [
        c
        for c in protocol._write_frame.mock_calls
        if isinstance(c.args[0], ash.NakFrame)
    ]

    assert bool(naks) is nak_expected
    assert protocol._in_reject_condition is nak_expected
