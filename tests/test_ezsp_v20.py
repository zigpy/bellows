import logging
from unittest.mock import MagicMock

import pytest

import bellows.ezsp
import bellows.ezsp.v19
import bellows.ezsp.v20
import bellows.types as t

from tests.common import mock_ezsp_commands
from tests.test_ezsp_v14 import EUI64, PACKET_INFO_BYTES, packet_info_layouts

V20_AND_LATER = [v for v in bellows.ezsp.EZSP._BY_VERSION if v >= 20]

# `sl_zigbee_rx_packet_info_t` gained the receive channel in EZSPv20
PACKET_INFO_V20_BYTES = PACKET_INFO_BYTES + b"\x0f"
PACKET_INFO_V20 = t.SlRxPacketInfoV20(
    sender_short_id=0x1234,
    sender_long_id=EUI64,
    binding_index=0xFF,
    address_index=0x03,
    last_hop_lqi=0xAA,
    last_hop_rssi=-60,
    last_hop_timestamp=0x01020304,
    channel=15,
)

PACKET_INFO_LAYOUTS = packet_info_layouts(PACKET_INFO_V20_BYTES, PACKET_INFO_V20)


@pytest.fixture
def ezsp_f():
    """EZSP v20 protocol handler."""
    ezsp = bellows.ezsp.v20.EZSPv20(MagicMock(), MagicMock())
    mock_ezsp_commands(ezsp)

    return ezsp


def test_ezsp_frame(ezsp_f):
    ezsp_f._seq = 0x22
    data = ezsp_f._ezsp_frame("version", 20)
    assert data == b"\x22\x00\x01\x00\x00\x14"


def test_ezsp_frame_rx(ezsp_f):
    """Test receiving a version frame."""
    ezsp_f(b"\x01\x01\x80\x00\x00\x01\x02\x34\x12")
    assert ezsp_f._handle_callback.call_count == 1
    assert ezsp_f._handle_callback.call_args[0][0] == "version"
    assert ezsp_f._handle_callback.call_args[0][1] == [0x01, 0x02, 0x1234]


def test_rx_packet_info_v20() -> None:
    packet_info, rest = t.SlRxPacketInfoV20.deserialize(PACKET_INFO_V20_BYTES)

    assert rest == b""
    assert packet_info == PACKET_INFO_V20
    assert packet_info.serialize() == PACKET_INFO_V20_BYTES


@pytest.mark.parametrize("version", V20_AND_LATER)
@pytest.mark.parametrize(
    ("name", "data", "expected"),
    PACKET_INFO_LAYOUTS,
    ids=[name for name, _, _ in PACKET_INFO_LAYOUTS],
)
def test_v20_packet_info_layouts(
    version: int, name: str, data: bytes, expected: dict
) -> None:
    """Callbacks carrying the packet info read the receive channel."""
    _, _, rx_schema = bellows.ezsp.EZSP._BY_VERSION[version].COMMANDS[name]
    result, rest = t.deserialize_dict(data, rx_schema)

    assert rest == b""
    assert result == expected


@pytest.mark.parametrize("version", V20_AND_LATER)
def test_mac_filter_match_message_handler(version: int) -> None:
    _, _, rx_schema = bellows.ezsp.EZSP._BY_VERSION[version].COMMANDS[
        "macFilterMatchMessageHandler"
    ]
    result, rest = t.deserialize_dict(
        b"\x34\x12" + b"\x01" + PACKET_INFO_V20_BYTES + b"\x03abc", rx_schema
    )

    assert rest == b""
    assert result == {
        "filterValueMatch": 0x1234,
        "legacyPassthroughType": t.EmberMacPassthroughType.MAC_PASSTHROUGH_SE_INTERPAN,
        "packetInfo": PACKET_INFO_V20,
        "messageContents": b"abc",
    }


def test_incoming_message_handler(ezsp_f, caplog) -> None:
    """The receive channel sits between the timestamp and the message."""
    aps_frame = t.EmberApsFrame(
        profileId=0x0104,
        clusterId=0x0006,
        sourceEndpoint=1,
        destinationEndpoint=1,
        options=t.EmberApsOption.APS_OPTION_NONE,
        groupId=0x0000,
        sequence=0xDE,
    )

    with caplog.at_level(logging.DEBUG):
        ezsp_f(
            b"\x42\x00\x01"  # seq + control bytes
            + t.uint16_t(0x0045).serialize()
            + t.EmberIncomingMessageType.INCOMING_UNICAST.serialize()
            + aps_frame.serialize()
            + PACKET_INFO_V20_BYTES
            + t.LVBytes(b"test message").serialize()
        )

    assert "Received command incomingMessageHandler" in caplog.text
    assert "trailing data" not in caplog.text
    ezsp_f._handle_callback.assert_called_once_with(
        "incomingMessageHandler",
        [
            t.EmberIncomingMessageType.INCOMING_UNICAST,
            aps_frame,
            0x1234,
            EUI64,
            0xFF,
            0x03,
            0xAA,
            -60,
            0x01020304,
            15,
            b"test message",
        ],
    )


@pytest.mark.parametrize(
    "name",
    [
        "incomingMessageHandler",
        "macPassthroughMessageHandler",
        "macFilterMatchMessageHandler",
        "incomingBootloadMessageHandler",
        "zllNetworkFoundHandler",
        "zllAddressAssignmentHandler",
    ],
)
def test_frame_ids_unchanged(name: str) -> None:
    assert (
        bellows.ezsp.v20.EZSPv20.COMMANDS[name][0]
        == bellows.ezsp.v19.EZSPv19.COMMANDS[name][0]
    )
