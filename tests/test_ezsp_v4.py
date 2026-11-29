import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, call

import pytest
import zigpy.state

import bellows.ezsp.v4
import bellows.types as t

from tests.common import mock_ezsp_commands


@pytest.fixture
def ezsp_f():
    """EZSP v4 protocol handler."""
    ezsp = bellows.ezsp.v4.EZSPv4(MagicMock(), MagicMock())
    mock_ezsp_commands(ezsp)

    return ezsp


def test_ezsp_frame(ezsp_f):
    ezsp_f._seq = 0x22
    data = ezsp_f._ezsp_frame("version", 6)
    assert data == b"\x22\x00\x00\x06"


def test_ezsp_frame_rx(ezsp_f):
    """Test receiving a version frame."""
    ezsp_f(b"\x01\x00\x00\x01\x02\x34\x12")
    assert ezsp_f._handle_callback.call_count == 1
    assert ezsp_f._handle_callback.call_args[0][0] == "version"
    assert ezsp_f._handle_callback.call_args[0][1] == [0x01, 0x02, 0x1234]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"allow_joins": True},
        {"allow_joins": True, "install_codes_only": True},
        {"allow_joins": False},
    ],
)
async def test_set_join_policy(ezsp_f, kwargs) -> None:
    # It's a no-op
    await ezsp_f.set_join_policy(**kwargs)
    assert len(ezsp_f.setPolicy.mock_calls) == 0


async def test_clear_transient_link_keys(ezsp_f) -> None:
    # It's a no-op
    await ezsp_f.clear_transient_link_keys()
    assert len(ezsp_f.clearTransientLinkKeys.mock_calls) == 0


async def test_read_child_data(ezsp_f):
    def get_child_data(index):
        if index == 0:
            status = t.EmberStatus.SUCCESS
        else:
            status = t.EmberStatus.NOT_JOINED

        return (
            status,
            t.EmberNodeId(0xC06B),
            t.EUI64.convert("00:0b:57:ff:fe:2b:d4:57"),
            t.EmberNodeType.SLEEPY_END_DEVICE,
        )

    ezsp_f.getChildData.side_effect = get_child_data

    child_data = [row async for row in ezsp_f.read_child_data()]
    assert child_data == [
        (
            0xC06B,
            t.EUI64.convert("00:0b:57:ff:fe:2b:d4:57"),
            t.EmberNodeType.SLEEPY_END_DEVICE,
        )
    ]


async def test_read_link_keys(ezsp_f):
    def get_key_table_entry(index):
        if index == 0:
            return (
                t.EmberStatus.SUCCESS,
                t.EmberKeyStruct(
                    bitmask=(
                        t.EmberKeyStructBitmask.KEY_IS_AUTHORIZED
                        | t.EmberKeyStructBitmask.KEY_HAS_PARTNER_EUI64
                        | t.EmberKeyStructBitmask.KEY_HAS_INCOMING_FRAME_COUNTER
                        | t.EmberKeyStructBitmask.KEY_HAS_OUTGOING_FRAME_COUNTER
                    ),
                    type=t.EmberKeyType.APPLICATION_LINK_KEY,
                    key=t.KeyData.convert("857C05003E761AF9689A49416A605C76"),
                    outgoingFrameCounter=3792973670,
                    incomingFrameCounter=1083290572,
                    sequenceNumber=147,
                    partnerEUI64=t.EUI64.convert("CC:CC:CC:FF:FE:E6:8E:CA"),
                ),
            )
        elif index == 1:
            return (
                t.EmberStatus.SUCCESS,
                t.EmberKeyStruct(
                    bitmask=(
                        t.EmberKeyStructBitmask.KEY_IS_AUTHORIZED
                        | t.EmberKeyStructBitmask.KEY_HAS_PARTNER_EUI64
                        | t.EmberKeyStructBitmask.KEY_HAS_INCOMING_FRAME_COUNTER
                        | t.EmberKeyStructBitmask.KEY_HAS_OUTGOING_FRAME_COUNTER
                    ),
                    type=t.EmberKeyType.APPLICATION_LINK_KEY,
                    key=t.KeyData.convert("CA02E8BB757C94F89339D39CB3CDA7BE"),
                    outgoingFrameCounter=2597245184,
                    incomingFrameCounter=824424412,
                    sequenceNumber=19,
                    partnerEUI64=t.EUI64.convert("EC:1B:BD:FF:FE:2F:41:A4"),
                ),
            )
        elif index >= 12:
            status = t.EmberStatus.INDEX_OUT_OF_RANGE
        else:
            status = t.EmberStatus.TABLE_ENTRY_ERASED

        return (
            status,
            t.EmberKeyStruct(
                bitmask=t.EmberKeyStructBitmask(244),
                type=t.EmberKeyType(0x46),
                key=t.KeyData.convert("b8a11c004b1200cdabcdabcdabcdabcd"),
                outgoingFrameCounter=8192,
                incomingFrameCounter=0,
                sequenceNumber=0,
                partnerEUI64=t.EUI64.convert("00:12:4b:00:1c:a1:b8:46"),
            ),
        )

    ezsp_f.getKeyTableEntry.side_effect = get_key_table_entry
    ezsp_f.getConfigurationValue.return_value = (t.EmberStatus.SUCCESS, 13)

    link_keys = [key async for key in ezsp_f.read_link_keys()]
    assert link_keys == [
        zigpy.state.Key(
            key=t.KeyData.convert("85:7C:05:00:3E:76:1A:F9:68:9A:49:41:6A:60:5C:76"),
            tx_counter=3792973670,
            rx_counter=1083290572,
            seq=0,  # Sequence number is 0
            partner_ieee=t.EUI64.convert("CC:CC:CC:FF:FE:E6:8E:CA"),
        ),
        zigpy.state.Key(
            key=t.KeyData.convert("CA:02:E8:BB:75:7C:94:F8:93:39:D3:9C:B3:CD:A7:BE"),
            tx_counter=2597245184,
            rx_counter=824424412,
            seq=0,  # Sequence number is 0
            partner_ieee=t.EUI64.convert("EC:1B:BD:FF:FE:2F:41:A4"),
        ),
    ]


async def test_get_network_key_and_tc_link_key(ezsp_f):
    def get_key(keyType):
        key = {
            t.EmberKeyType.CURRENT_NETWORK_KEY: t.EmberKeyStruct(
                bitmask=(
                    t.EmberKeyStructBitmask.KEY_HAS_OUTGOING_FRAME_COUNTER
                    | t.EmberKeyStructBitmask.KEY_HAS_SEQUENCE_NUMBER
                ),
                type=t.EmberKeyType.CURRENT_NETWORK_KEY,
                key=t.KeyData.convert("2ccade06b3090c310315b3d574d3c85a"),
                outgoingFrameCounter=118785,
                incomingFrameCounter=0,
                sequenceNumber=108,
                partnerEUI64=t.EUI64.convert("00:00:00:00:00:00:00:00"),
            ),
            t.EmberKeyType.TRUST_CENTER_LINK_KEY: t.EmberKeyStruct(
                bitmask=(
                    t.EmberKeyStructBitmask.KEY_IS_AUTHORIZED
                    | t.EmberKeyStructBitmask.KEY_HAS_PARTNER_EUI64
                    | t.EmberKeyStructBitmask.KEY_HAS_OUTGOING_FRAME_COUNTER
                ),
                type=t.EmberKeyType.TRUST_CENTER_LINK_KEY,
                key=t.KeyData.convert("abcdabcdabcdabcdabcdabcdabcdabcd"),
                outgoingFrameCounter=8712428,
                incomingFrameCounter=0,
                sequenceNumber=0,
                partnerEUI64=t.EUI64.convert("00:12:4b:00:1c:a1:b8:46"),
            ),
        }[keyType]

        return (t.EmberStatus.SUCCESS, key)

    ezsp_f.getKey.side_effect = get_key

    assert (await ezsp_f.get_network_key()) == zigpy.state.Key(
        key=t.KeyData.convert("2ccade06b3090c310315b3d574d3c85a"),
        seq=108,
        tx_counter=118785,
    )

    assert (await ezsp_f.get_tc_link_key()) == zigpy.state.Key(
        key=t.KeyData.convert("abcdabcdabcdabcdabcdabcdabcdabcd"),
        seq=0,
        tx_counter=8712428,
        partner_ieee=t.EUI64.convert("00:12:4b:00:1c:a1:b8:46"),
    )


async def test_write_child_data(ezsp_f) -> None:
    # It's a no-op
    await ezsp_f.write_child_data(
        {
            t.EUI64.convert("00:0b:57:ff:fe:2b:d4:57"): 0xC06B,
            t.EUI64.convert("00:18:4b:00:1c:a1:b8:46"): 0x1234,
        }
    )


async def test_read_address_table(ezsp_f) -> None:
    # It's a no-op but still an async generator
    async for nwk, eui64 in ezsp_f.read_address_table():
        pass


async def test_write_link_keys(ezsp_f, caplog) -> None:
    ezsp_f.addOrUpdateKeyTableEntry.side_effect = [
        (t.EmberStatus.SUCCESS,),
        (t.EmberStatus.ERR_FATAL,),
    ]

    with caplog.at_level(logging.WARNING):
        await ezsp_f.write_link_keys(
            [
                zigpy.state.Key(
                    key=t.KeyData.convert("2ccade06b3090c310315b3d574d3c85a"),
                    seq=108,
                    tx_counter=1234,
                    rx_counter=5678,
                    partner_ieee=t.EUI64.convert("11:11:11:11:11:11:11:11"),
                ),
                zigpy.state.Key(
                    key=t.KeyData.convert("abcdabcdabcdabcdabcdabcdabcdabcd"),
                    seq=123,
                    tx_counter=2345,
                    rx_counter=98314,
                    partner_ieee=t.EUI64.convert("22:22:22:22:22:22:22:22"),
                ),
            ]
        )

    assert ezsp_f.addOrUpdateKeyTableEntry.mock_calls == [
        call(
            address=t.EUI64.convert("11:11:11:11:11:11:11:11"),
            linkKey=True,
            keyData=t.KeyData.convert("2ccade06b3090c310315b3d574d3c85a"),
        ),
        call(
            address=t.EUI64.convert("22:22:22:22:22:22:22:22"),
            linkKey=True,
            keyData=t.KeyData.convert("abcdabcdabcdabcdabcdabcdabcdabcd"),
        ),
    ]

    assert (
        "Couldn't add Key(key=ab:cd:ab:cd:ab:cd:ab:cd:ab:cd:ab:cd:ab:cd:ab:cd"
        in caplog.text
    )


async def test_initialize_network(ezsp_f) -> None:
    ezsp_f.networkInitExtended.return_value = (t.EmberStatus.SUCCESS,)
    assert await ezsp_f.initialize_network() == t.sl_Status.OK
    assert ezsp_f.networkInitExtended.mock_calls == [
        call(networkInitStruct=t.EmberNetworkInitBitmask.NETWORK_INIT_NO_OPTIONS)
    ]


async def test_write_nwk_frame_counter(ezsp_f) -> None:
    # No-op
    await ezsp_f.write_nwk_frame_counter(12345678)


async def test_write_aps_frame_counter(ezsp_f) -> None:
    # No-op
    await ezsp_f.write_aps_frame_counter(12345678)


async def test_factory_reset(ezsp_f) -> None:
    ezsp_f.clearKeyTable.return_value = (t.EmberStatus.SUCCESS,)
    await ezsp_f.factory_reset()

    assert ezsp_f.clearKeyTable.mock_calls == [call()]


async def test_leave_network(ezsp_f) -> None:
    ezsp_f.leaveNetwork.return_value = (t.EmberStatus.SUCCESS,)
    assert await ezsp_f.leave_network() == t.sl_Status.OK
    assert ezsp_f.leaveNetwork.mock_calls == [call()]


@pytest.mark.parametrize(
    "options",
    [
        t.SlZigbeeLeaveNetworkOption.WITH_OPTION_REJOIN,
        t.SlZigbeeLeaveNetworkOption.IS_REQUESTED,
    ],
)
async def test_leave_network_options_unsupported(
    ezsp_f, options: t.SlZigbeeLeaveNetworkOption
) -> None:
    with pytest.raises(ValueError):
        await ezsp_f.leave_network(options=options)

    assert ezsp_f.leaveNetwork.mock_calls == []


async def test_send_unicast(ezsp_f) -> None:
    ezsp_f.sendUnicast.return_value = (t.EmberStatus.SUCCESS, 0x42)
    status, message_tag = await ezsp_f.send_unicast(
        nwk=0x1234,
        aps_frame=t.EmberApsFrame(),
        message_tag=0x42,
        data=b"hello",
    )

    assert status == t.sl_Status.OK
    assert message_tag == 0x42
    assert ezsp_f.sendUnicast.mock_calls == [
        call(
            type=t.EmberOutgoingMessageType.OUTGOING_DIRECT,
            indexOrDestination=t.EmberNodeId(0x1234),
            apsFrame=t.EmberApsFrame(),
            messageTag=0x42,
            messageContents=b"hello",
        )
    ]


async def test_send_multicast(ezsp_f) -> None:
    ezsp_f.sendMulticast.return_value = (t.EmberStatus.SUCCESS, 0x42)
    status, message_tag = await ezsp_f.send_multicast(
        aps_frame=t.EmberApsFrame(),
        radius=12,
        non_member_radius=34,
        message_tag=0x42,
        data=b"hello",
    )

    assert status == t.sl_Status.OK
    assert message_tag == 0x42
    assert ezsp_f.sendMulticast.mock_calls == [
        call(
            apsFrame=t.EmberApsFrame(),
            hops=12,
            nonmemberRadius=34,
            messageTag=0x42,
            messageContents=b"hello",
        )
    ]


async def test_send_broadcast(ezsp_f) -> None:
    ezsp_f.sendBroadcast.return_value = (t.EmberStatus.SUCCESS, 0x42)
    status, message_tag = await ezsp_f.send_broadcast(
        address=t.BroadcastAddress.ALL_ROUTERS_AND_COORDINATOR,
        aps_frame=t.EmberApsFrame(),
        radius=12,
        message_tag=0x42,
        aps_sequence=34,
        data=b"hello",
    )

    assert status == t.sl_Status.OK
    assert message_tag == 0x42
    assert ezsp_f.sendBroadcast.mock_calls == [
        call(
            destination=t.BroadcastAddress.ALL_ROUTERS_AND_COORDINATOR,
            apsFrame=t.EmberApsFrame(),
            radius=12,
            messageTag=0x42,
            messageContents=b"hello",
        )
    ]


async def test_send_multicast_with_alias(ezsp_f) -> None:
    with pytest.raises(NotImplementedError):
        await ezsp_f.send_multicast(
            aps_frame=t.EmberApsFrame(),
            radius=12,
            non_member_radius=34,
            message_tag=0x42,
            data=b"hello",
            alias=t.NWK(0xABCD),
            alias_seq=t.uint8_t(0x56),
        )

    assert len(ezsp_f.sendMulticast.mock_calls) == 0


async def test_send_broadcast_with_alias(ezsp_f) -> None:
    ezsp_f.proxyBroadcast.return_value = (t.EmberStatus.SUCCESS, 0x42)
    status, message_tag = await ezsp_f.send_broadcast(
        address=t.BroadcastAddress.RX_ON_WHEN_IDLE,
        aps_frame=t.EmberApsFrame(),
        radius=12,
        message_tag=0x42,
        aps_sequence=34,
        data=b"hello",
        alias=t.NWK(0xABCD),
        alias_seq=t.uint8_t(0x56),
    )

    assert status == t.sl_Status.OK
    assert message_tag == 0x42
    assert len(ezsp_f.sendBroadcast.mock_calls) == 0
    assert ezsp_f.proxyBroadcast.mock_calls == [
        call(
            source=0xABCD,
            destination=t.BroadcastAddress.RX_ON_WHEN_IDLE,
            nwkSequence=0x56,
            apsFrame=t.EmberApsFrame(),
            radius=12,
            messageTag=0x42,
            messageContents=b"hello",
        )
    ]


async def test_source_route(ezsp_f) -> None:
    ezsp_f.setSourceRoute.return_value = (t.EmberStatus.SUCCESS,)

    status = await ezsp_f.set_source_route(nwk=0x1234, relays=[0x5678, 0xABCD])
    assert status == t.sl_Status.OK

    assert ezsp_f.setSourceRoute.mock_calls == [
        call(destination=0x1234, relayList=[0x5678, 0xABCD])
    ]


async def test_add_transient_link_key(ezsp_f) -> None:
    # It's a no-op
    status = await ezsp_f.add_transient_link_key(
        ieee=t.EUI64.convert("ff:ff:ff:ff:ff:ff:ff:ff"),
        key=t.KeyData("ZigBeeAlliance09"),
    )
    assert status == t.sl_Status.OK


@pytest.mark.parametrize("length", [40, 41])
async def test_read_counters(ezsp_f, length: int) -> None:
    """Test parsing of a `readCounters` response, including truncation."""
    ezsp_f.readCounters.return_value = (list(range(length)),)
    ezsp_f.readAndClearCounters.return_value = (list(range(length)),)
    counters1 = await ezsp_f.read_counters()
    counters2 = await ezsp_f.read_and_clear_counters()
    assert (
        ezsp_f.readCounters.mock_calls
        == ezsp_f.readAndClearCounters.mock_calls
        == [call()]
    )

    assert counters1 == counters2 == {t.EmberCounterType(i): i for i in range(length)}


async def test_set_extended_timeout_no_entry(ezsp_f) -> None:
    # Typical invocation
    ezsp_f.getExtendedTimeout.return_value = (t.Bool.false,)
    ezsp_f.lookupNodeIdByEui64.return_value = (0xFFFF,)  # No address table entry
    ezsp_f.getConfigurationValue.return_value = (t.EmberStatus.SUCCESS, 8)
    ezsp_f.replaceAddressTableEntry.return_value = (
        t.EmberStatus.SUCCESS,
        t.EUI64.convert("ff:ff:ff:ff:ff:ff:ff:ff"),
        0xFFFF,
        t.Bool.false,
    )

    await ezsp_f.set_extended_timeout(
        nwk=0x1234,
        ieee=t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:11"),
        extended_timeout=True,
    )

    assert ezsp_f.getExtendedTimeout.mock_calls == [
        call(remoteEui64=t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:11"))
    ]
    assert ezsp_f.lookupNodeIdByEui64.mock_calls == [
        call(eui64=t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:11"))
    ]
    assert ezsp_f.getConfigurationValue.mock_calls == [
        call(t.EzspConfigId.CONFIG_ADDRESS_TABLE_SIZE)
    ]
    assert ezsp_f.replaceAddressTableEntry.mock_calls == [
        call(
            addressTableIndex=0,
            newEui64=t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:11"),
            newId=0x1234,
            newExtendedTimeout=True,
        )
    ]

    # The address table size is cached and the next free slot is used
    await ezsp_f.set_extended_timeout(
        nwk=0x5678,
        ieee=t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:22"),
        extended_timeout=True,
    )

    # Still called only once
    assert ezsp_f.getConfigurationValue.mock_calls == [
        call(t.EzspConfigId.CONFIG_ADDRESS_TABLE_SIZE)
    ]

    assert ezsp_f.replaceAddressTableEntry.mock_calls == [
        call(
            addressTableIndex=0,
            newEui64=t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:11"),
            newId=0x1234,
            newExtendedTimeout=True,
        ),
        call(
            addressTableIndex=1,
            newEui64=t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:22"),
            newId=0x5678,
            newExtendedTimeout=True,
        ),
    ]


async def test_set_extended_timeout_already_set(ezsp_f) -> None:
    # No-op, it's already set
    ezsp_f.setExtendedTimeout.return_value = ()
    ezsp_f.getExtendedTimeout.return_value = (t.Bool.true,)

    await ezsp_f.set_extended_timeout(
        nwk=0x1234,
        ieee=t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:11"),
        extended_timeout=True,
    )

    assert ezsp_f.getExtendedTimeout.mock_calls == [
        call(remoteEui64=t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:11"))
    ]
    assert ezsp_f.setExtendedTimeout.mock_calls == []


async def test_set_extended_timeout_already_have_entry(ezsp_f) -> None:
    # An address table entry is present
    ezsp_f.setExtendedTimeout.return_value = ()
    ezsp_f.getExtendedTimeout.return_value = (t.Bool.false,)
    ezsp_f.lookupNodeIdByEui64.return_value = (0x1234,)

    await ezsp_f.set_extended_timeout(
        nwk=0x1234,
        ieee=t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:11"),
        extended_timeout=True,
    )

    assert ezsp_f.getExtendedTimeout.mock_calls == [
        call(remoteEui64=t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:11"))
    ]
    assert ezsp_f.lookupNodeIdByEui64.mock_calls == [
        call(eui64=t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:11"))
    ]
    assert ezsp_f.setExtendedTimeout.mock_calls == [
        call(
            remoteEui64=t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:11"), extendedTimeout=True
        )
    ]


async def test_set_extended_timeout_table_wraps(ezsp_f) -> None:
    # Once every slot has been used, replacement is round-robin
    ezsp_f.getExtendedTimeout.return_value = (t.Bool.false,)
    ezsp_f.lookupNodeIdByEui64.return_value = (0xFFFF,)
    ezsp_f.getConfigurationValue.return_value = (t.EmberStatus.SUCCESS, 2)
    ezsp_f.replaceAddressTableEntry.return_value = (
        t.EmberStatus.SUCCESS,
        t.EUI64.convert("ff:ff:ff:ff:ff:ff:ff:ff"),
        0xFFFF,
        t.Bool.false,
    )

    for i in range(3):
        await ezsp_f.set_extended_timeout(
            nwk=0x1234 + i,
            ieee=t.EUI64.convert(f"aa:bb:cc:dd:ee:ff:00:1{i}"),
            extended_timeout=True,
        )

    assert [
        c.kwargs["addressTableIndex"]
        for c in ezsp_f.replaceAddressTableEntry.mock_calls
    ] == [0, 1, 0]


async def test_set_extended_timeout_bad_table_size(ezsp_f) -> None:
    ezsp_f.setExtendedTimeout.return_value = ()
    ezsp_f.getExtendedTimeout.return_value = (t.Bool.false,)
    ezsp_f.lookupNodeIdByEui64.return_value = (0xFFFF,)
    ezsp_f.getConfigurationValue.return_value = (t.EmberStatus.ERR_FATAL, 0xFF)

    await ezsp_f.set_extended_timeout(
        nwk=0x1234,
        ieee=t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:11"),
        extended_timeout=True,
    )

    assert ezsp_f.getExtendedTimeout.mock_calls == [
        call(remoteEui64=t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:11"))
    ]
    assert ezsp_f.lookupNodeIdByEui64.mock_calls == [
        call(eui64=t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:11"))
    ]
    assert ezsp_f.getConfigurationValue.mock_calls == [
        call(t.EzspConfigId.CONFIG_ADDRESS_TABLE_SIZE)
    ]


IEEE_A = t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:11")
IEEE_B = t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:22")
IEEE_C = t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:33")


def _reset_extended_timeout_mocks(ezsp_f) -> None:
    for cmd in (
        ezsp_f.getExtendedTimeout,
        ezsp_f.lookupNodeIdByEui64,
        ezsp_f.setExtendedTimeout,
        ezsp_f.replaceAddressTableEntry,
    ):
        cmd.reset_mock(return_value=False, side_effect=False)


def _mock_no_entry(ezsp_f, table_size: int = 8) -> None:
    ezsp_f.setExtendedTimeout.return_value = ()
    ezsp_f.getExtendedTimeout.return_value = (t.Bool.false,)
    ezsp_f.lookupNodeIdByEui64.return_value = (0xFFFF,)
    ezsp_f.getConfigurationValue.return_value = (t.EmberStatus.SUCCESS, table_size)
    ezsp_f.replaceAddressTableEntry.return_value = (
        t.EmberStatus.SUCCESS,
        t.EUI64.convert("ff:ff:ff:ff:ff:ff:ff:ff"),
        0xFFFF,
        t.Bool.false,
    )


async def test_set_extended_timeout_cached_own_entry(ezsp_f) -> None:
    """The flag in an address table entry bellows wrote is not read back."""
    _mock_no_entry(ezsp_f)

    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_A, extended_timeout=True)
    assert len(ezsp_f.replaceAddressTableEntry.mock_calls) == 1

    _reset_extended_timeout_mocks(ezsp_f)
    ezsp_f.setExtendedTimeout.return_value = ()

    # Already set: no round-trips at all
    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_A, extended_timeout=True)

    assert ezsp_f.getExtendedTimeout.mock_calls == []
    assert ezsp_f.setExtendedTimeout.mock_calls == []

    # A change is written straight into the entry. The stack may set the flag of a
    # sleepy node on its own, so clearing it is written every time.
    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_A, extended_timeout=False)
    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_A, extended_timeout=False)
    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_A, extended_timeout=True)
    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_A, extended_timeout=True)

    assert ezsp_f.getExtendedTimeout.mock_calls == []
    assert ezsp_f.lookupNodeIdByEui64.mock_calls == []
    assert ezsp_f.replaceAddressTableEntry.mock_calls == []
    assert ezsp_f.setExtendedTimeout.mock_calls == [
        call(remoteEui64=IEEE_A, extendedTimeout=False),
        call(remoteEui64=IEEE_A, extendedTimeout=False),
        call(remoteEui64=IEEE_A, extendedTimeout=True),
    ]


async def test_set_extended_timeout_cached_own_entry_not_sleepy(ezsp_f) -> None:
    """A cleared flag in bellows' own entry is cached for a node that isn't sleepy."""
    _mock_no_entry(ezsp_f)

    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_A, extended_timeout=True)

    _reset_extended_timeout_mocks(ezsp_f)
    ezsp_f.setExtendedTimeout.return_value = ()

    for _ in range(2):
        await ezsp_f.set_extended_timeout(
            nwk=0x1234, ieee=IEEE_A, extended_timeout=False, sleepy=False
        )

    assert ezsp_f.getExtendedTimeout.mock_calls == []
    assert ezsp_f.setExtendedTimeout.mock_calls == [
        call(remoteEui64=IEEE_A, extendedTimeout=False)
    ]


async def test_set_extended_timeout_cached_unset(ezsp_f) -> None:
    """A flag that is not set is only read once for nodes that are not sleepy."""
    ezsp_f.getExtendedTimeout.return_value = (t.Bool.false,)

    for _ in range(3):
        await ezsp_f.set_extended_timeout(
            nwk=0x1234, ieee=IEEE_A, extended_timeout=False, sleepy=False
        )

    assert ezsp_f.getExtendedTimeout.mock_calls == [call(remoteEui64=IEEE_A)]
    assert ezsp_f.setExtendedTimeout.mock_calls == []

    # The same node may be sleepy after all (e.g. its node descriptor is gone)
    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_A, extended_timeout=False)
    assert len(ezsp_f.getExtendedTimeout.mock_calls) == 2


async def test_set_extended_timeout_sleepy_unset_not_cached(ezsp_f) -> None:
    """The stack sets the flag of sleepy nodes on its own, an unset flag is read."""
    ezsp_f.setExtendedTimeout.return_value = ()
    ezsp_f.getExtendedTimeout.return_value = (t.Bool.false,)
    ezsp_f.lookupNodeIdByEui64.return_value = (0x1234,)

    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_A, extended_timeout=False)

    # E.g. after an end device announcement from the sleepy node
    ezsp_f.getExtendedTimeout.return_value = (t.Bool.true,)
    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_A, extended_timeout=False)

    assert len(ezsp_f.getExtendedTimeout.mock_calls) == 2
    assert ezsp_f.setExtendedTimeout.mock_calls == [
        call(remoteEui64=IEEE_A, extendedTimeout=False)
    ]


async def test_set_extended_timeout_child(ezsp_f) -> None:
    """A flag set outside of bellows' own entries is always read again."""
    # Children always report the flag as set, clearing it does not stick
    ezsp_f.setExtendedTimeout.return_value = ()
    ezsp_f.getExtendedTimeout.return_value = (t.Bool.true,)
    ezsp_f.lookupNodeIdByEui64.return_value = (0x1234,)

    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_A, extended_timeout=True)
    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_A, extended_timeout=True)
    assert len(ezsp_f.getExtendedTimeout.mock_calls) == 2

    # Clearing it is not cached either, children are sleepy
    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_A, extended_timeout=False)
    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_A, extended_timeout=False)
    assert len(ezsp_f.getExtendedTimeout.mock_calls) == 4
    assert ezsp_f.setExtendedTimeout.mock_calls == [
        call(remoteEui64=IEEE_A, extendedTimeout=False),
        call(remoteEui64=IEEE_A, extendedTimeout=False),
    ]


async def test_set_extended_timeout_foreign_entry_set(ezsp_f) -> None:
    """Setting the flag in an entry bellows did not write forgets the cached flag."""
    ezsp_f.setExtendedTimeout.return_value = ()
    ezsp_f.getExtendedTimeout.return_value = (t.Bool.false,)
    ezsp_f.lookupNodeIdByEui64.return_value = (0x1234,)

    await ezsp_f.set_extended_timeout(
        nwk=0x1234, ieee=IEEE_A, extended_timeout=False, sleepy=False
    )
    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_A, extended_timeout=True)

    # E.g. a trust center address cache entry, which the stack may reuse
    ezsp_f.getExtendedTimeout.return_value = (t.Bool.true,)
    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_A, extended_timeout=True)
    await ezsp_f.set_extended_timeout(
        nwk=0x1234, ieee=IEEE_A, extended_timeout=False, sleepy=False
    )

    assert len(ezsp_f.getExtendedTimeout.mock_calls) == 4
    assert ezsp_f.setExtendedTimeout.mock_calls == [
        call(remoteEui64=IEEE_A, extendedTimeout=True),
        call(remoteEui64=IEEE_A, extendedTimeout=False),
    ]


async def test_set_extended_timeout_no_address_table_not_cached(ezsp_f) -> None:
    """Without an address table, setting the flag may not stick."""
    ezsp_f.setExtendedTimeout.return_value = ()
    ezsp_f.getExtendedTimeout.return_value = (t.Bool.false,)
    ezsp_f.lookupNodeIdByEui64.return_value = (0xFFFF,)
    ezsp_f.getConfigurationValue.return_value = (t.EmberStatus.SUCCESS, 0)

    for _ in range(2):
        await ezsp_f.set_extended_timeout(
            nwk=0x1234, ieee=IEEE_A, extended_timeout=True
        )

    assert len(ezsp_f.getExtendedTimeout.mock_calls) == 2
    assert ezsp_f.setExtendedTimeout.mock_calls == 2 * [
        call(remoteEui64=IEEE_A, extendedTimeout=True)
    ]


async def test_set_extended_timeout_eviction(ezsp_f) -> None:
    """A device whose entry is replaced loses its cached flag."""
    _mock_no_entry(ezsp_f, table_size=2)

    for ieee in (IEEE_A, IEEE_B, IEEE_C):
        await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=ieee, extended_timeout=True)

    # B is still cached
    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_B, extended_timeout=True)
    assert len(ezsp_f.getExtendedTimeout.mock_calls) == 3

    # A was evicted by C, so it is read again and gets a new entry, evicting B
    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_A, extended_timeout=True)
    assert len(ezsp_f.getExtendedTimeout.mock_calls) == 4
    assert [
        (c.kwargs["addressTableIndex"], c.kwargs["newEui64"])
        for c in ezsp_f.replaceAddressTableEntry.mock_calls
    ] == [(0, IEEE_A), (1, IEEE_B), (0, IEEE_C), (1, IEEE_A)]

    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_B, extended_timeout=True)
    assert len(ezsp_f.getExtendedTimeout.mock_calls) == 5


async def test_set_extended_timeout_replace_failed(ezsp_f) -> None:
    """A failed address table write is not cached."""
    _mock_no_entry(ezsp_f)
    ezsp_f.replaceAddressTableEntry.return_value = (
        t.EmberStatus.ERR_FATAL,
        t.EUI64.convert("ff:ff:ff:ff:ff:ff:ff:ff"),
        0xFFFF,
        t.Bool.false,
    )

    for _ in range(2):
        await ezsp_f.set_extended_timeout(
            nwk=0x1234, ieee=IEEE_A, extended_timeout=True
        )

    assert len(ezsp_f.getExtendedTimeout.mock_calls) == 2
    assert len(ezsp_f.replaceAddressTableEntry.mock_calls) == 2


async def test_set_extended_timeout_own_entry_write_fails(ezsp_f) -> None:
    """A write to bellows' own entry that fails leaves nothing cached."""
    _mock_no_entry(ezsp_f)

    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_A, extended_timeout=True)

    # The NCP may have applied it before the response was lost
    ezsp_f.setExtendedTimeout.side_effect = asyncio.TimeoutError()

    with pytest.raises(asyncio.TimeoutError):
        await ezsp_f.set_extended_timeout(
            nwk=0x1234, ieee=IEEE_A, extended_timeout=False
        )

    ezsp_f.setExtendedTimeout.side_effect = None
    ezsp_f.setExtendedTimeout.return_value = ()

    # Setting it back is not skipped
    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_A, extended_timeout=True)

    assert ezsp_f.setExtendedTimeout.mock_calls == [
        call(remoteEui64=IEEE_A, extendedTimeout=False),
        call(remoteEui64=IEEE_A, extendedTimeout=True),
    ]


async def test_set_extended_timeout_replace_raises(ezsp_f) -> None:
    """An address table write that fails leaves nothing cached."""
    _mock_no_entry(ezsp_f)

    # Cached as unset, the node is not sleepy
    await ezsp_f.set_extended_timeout(
        nwk=0x1234, ieee=IEEE_A, extended_timeout=False, sleepy=False
    )
    assert len(ezsp_f.getExtendedTimeout.mock_calls) == 1

    ezsp_f.replaceAddressTableEntry.side_effect = asyncio.TimeoutError()

    with pytest.raises(asyncio.TimeoutError):
        await ezsp_f.set_extended_timeout(
            nwk=0x1234, ieee=IEEE_A, extended_timeout=True
        )

    # The NCP may hold the flag now, so clearing it is not skipped
    ezsp_f.getExtendedTimeout.return_value = (t.Bool.true,)
    ezsp_f.lookupNodeIdByEui64.return_value = (0x1234,)
    await ezsp_f.set_extended_timeout(
        nwk=0x1234, ieee=IEEE_A, extended_timeout=False, sleepy=False
    )

    assert len(ezsp_f.getExtendedTimeout.mock_calls) == 3
    assert ezsp_f.setExtendedTimeout.mock_calls == [
        call(remoteEui64=IEEE_A, extendedTimeout=False)
    ]


async def test_forget_extended_timeouts(ezsp_f) -> None:
    _mock_no_entry(ezsp_f)

    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_A, extended_timeout=True)
    ezsp_f.forget_extended_timeouts()

    # The flag is read again and the entry is not assumed to be bellows' own
    ezsp_f.getExtendedTimeout.return_value = (t.Bool.true,)
    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_A, extended_timeout=True)
    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_A, extended_timeout=True)

    assert len(ezsp_f.getExtendedTimeout.mock_calls) == 3
    assert len(ezsp_f.replaceAddressTableEntry.mock_calls) == 1


async def test_forget_extended_timeouts_during_replace(ezsp_f) -> None:
    """An entry written while the caches are forgotten is not recorded."""
    _mock_no_entry(ezsp_f)
    entry = ezsp_f.replaceAddressTableEntry.return_value

    async def replace(**kwargs):
        # E.g. a network change while the response is awaited
        ezsp_f.forget_extended_timeouts()
        return entry

    ezsp_f.replaceAddressTableEntry.side_effect = replace
    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_A, extended_timeout=True)

    assert ezsp_f._address_table_entries == {}
    assert ezsp_f._extended_timeouts == {}

    # The flag is read again
    ezsp_f.replaceAddressTableEntry.side_effect = None
    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_A, extended_timeout=True)

    assert len(ezsp_f.getExtendedTimeout.mock_calls) == 2
    assert ezsp_f._extended_timeouts == {IEEE_A: True}


async def test_forget_extended_timeouts_during_own_entry_write(ezsp_f) -> None:
    """A flag written while the caches are forgotten is not cached."""
    _mock_no_entry(ezsp_f)
    await ezsp_f.set_extended_timeout(nwk=0x1234, ieee=IEEE_A, extended_timeout=True)

    async def set_extended_timeout(**kwargs):
        ezsp_f.forget_extended_timeouts()
        return ()

    ezsp_f.setExtendedTimeout.side_effect = set_extended_timeout
    await ezsp_f.set_extended_timeout(
        nwk=0x1234, ieee=IEEE_A, extended_timeout=False, sleepy=False
    )

    assert ezsp_f._address_table_entries == {}
    assert ezsp_f._extended_timeouts == {}


async def test_forget_extended_timeouts_during_read(ezsp_f) -> None:
    """A flag read while the caches are forgotten is not cached."""
    _mock_no_entry(ezsp_f)

    async def get_extended_timeout(**kwargs):
        ezsp_f.forget_extended_timeouts()
        return (t.Bool.false,)

    ezsp_f.getExtendedTimeout.side_effect = get_extended_timeout
    await ezsp_f.set_extended_timeout(
        nwk=0x1234, ieee=IEEE_A, extended_timeout=False, sleepy=False
    )

    assert ezsp_f._extended_timeouts == {}


async def test_send_concurrency(ezsp_f, caplog) -> None:
    async def send_data(data: bytes) -> None:
        await asyncio.sleep(0.1)

        rsp_data = bytearray(data)
        rsp_data[1] |= 0x80

        ezsp_f.__call__(rsp_data)

    ezsp_f._gw.send_data = AsyncMock(side_effect=send_data)

    with caplog.at_level(logging.DEBUG):
        await asyncio.gather(
            ezsp_f.command("nop"),
            ezsp_f.command("nop"),
            ezsp_f.command("nop"),
            ezsp_f.command("nop"),
        )

    # All but the first queue up
    assert caplog.text.count("Send semaphore is locked, delaying before sending") == 3
    assert caplog.text.count("s delay") == 3


async def test_clear_gp_tables(ezsp_f) -> None:
    """There is no Green Power table clearing before EZSPv6."""
    await ezsp_f.clear_gp_tables()
