import asyncio
import contextlib
from datetime import timedelta
import importlib.metadata
import logging
import time
from unittest.mock import AsyncMock, MagicMock, PropertyMock, call, patch, sentinel

import pytest
import zigpy.backups
import zigpy.config
import zigpy.device
import zigpy.exceptions
import zigpy.types as zigpy_t
import zigpy.zdo.types as zdo_t
import zigpy.zgp.types as zgp_t

from bellows.ash import NcpFailure
import bellows.config as config
from bellows.exception import (
    ControllerError,
    EzspError,
    InvalidCommandError,
    InvalidTxPower,
    XncpStatusError,
)
import bellows.ezsp as ezsp
from bellows.ezsp.v9.commands import GetTokenDataRsp
from bellows.ezsp.v13.commands import COMMANDS as COMMANDS_v13
from bellows.ezsp.v19.commands import COMMANDS as COMMANDS_v19
from bellows.ezsp.xncp import (
    MAX_XNCP_PAYLOAD_LENGTH,
    FirmwareFeatures,
    FlowControlType,
    GetChipInfoRsp,
    GetRouteTableEntryRsp,
    GetTxPowerInfoRsp,
    SendUnicastFlags,
    SendUnicastReq,
    XncpStatus,
)
from bellows.multicast import Multicast
import bellows.types
import bellows.types as t
import bellows.types.struct
import bellows.uart as uart
import bellows.zigbee.application
from bellows.zigbee.application import DEFAULT_TX_POWER, ControllerApplication
import bellows.zigbee.device
from bellows.zigbee.device import EZSPEndpoint, EZSPGroupEndpoint
from bellows.zigbee.util import map_rssi_to_energy

from tests.common import mock_ezsp_commands

APP_CONFIG = {
    config.CONF_DEVICE: {
        zigpy.config.CONF_DEVICE_PATH: "/dev/null",
        zigpy.config.CONF_DEVICE_BAUDRATE: 115200,
    },
    zigpy.config.CONF_DATABASE: None,
    zigpy.config.CONF_STARTUP_ENERGY_SCAN: False,
}

MSG_TAG = t.uint8_t(0x42)

# Every `SendUnicastReq` field but `data` is fixed-size, so the largest unicast payload
# that still fits in a single combined send command is a simple subtraction
MAX_COMBINED_SEND_DATA_LENGTH = MAX_XNCP_PAYLOAD_LENGTH - len(
    SendUnicastReq(
        flags=SendUnicastFlags.NONE,
        destination=t.EmberNodeId(0x0000),
        aps_frame=t.EmberApsFrame(
            profileId=0x0000,
            clusterId=0x0000,
            sourceEndpoint=0x00,
            destinationEndpoint=0x00,
            options=t.EmberApsOption(0),
            groupId=0x0000,
            sequence=0x00,
        ),
        message_tag=MSG_TAG,
        data=b"",
    ).serialize()
)


@pytest.fixture
def ieee(init=0):
    return t.EUI64(map(t.uint8_t, range(init, init + 8)))


@pytest.fixture
def make_app(monkeypatch, ieee):
    def inner(config, send_timeout: float = 0.05, **kwargs):
        app_cfg = {**APP_CONFIG, **config}
        app = ControllerApplication(app_cfg)

        app._ezsp = _create_app_for_startup(
            app, nwk_type=t.EmberNodeType.COORDINATOR, ieee=ieee, **kwargs
        )
        monkeypatch.setattr(
            bellows.zigbee.application, "MESSAGE_SEND_TIMEOUT_MAINS", send_timeout
        )
        monkeypatch.setattr(
            bellows.zigbee.application, "MESSAGE_SEND_TIMEOUT_BATTERY", send_timeout
        )
        app._ctrl_event.set()
        app._in_flight_msg = asyncio.Semaphore()
        app.handle_message = MagicMock()
        app.packet_received = MagicMock()

        return app

    return inner


@pytest.fixture
def app(make_app):
    return make_app({})


@pytest.fixture
def aps():
    f = t.EmberApsFrame()
    f.profileId = 99
    f.sourceEndpoint = 8
    f.clusterId = 6
    f.destinationEndpoint = 8
    f.sequence = 100
    return f


def _create_app_for_startup(
    app,
    nwk_type,
    ieee,
    auto_form=False,
    init=bellows.types.sl_Status.OK,
    ezsp_version=8,
    board_info=True,
    network_state=t.EmberNetworkStatus.JOINED_NETWORK,
):
    nwk_params = bellows.types.struct.EmberNetworkParameters(
        extendedPanId=t.ExtendedPanId.convert("aa:bb:cc:dd:ee:ff:aa:bb"),
        panId=t.EmberPanId(0x55AA),
        radioTxPower=8,
        radioChannel=25,
        joinMethod=t.EmberJoinMethod.USE_MAC_ASSOCIATION,
        nwkManagerId=t.EmberNodeId(0x0000),
        nwkUpdateId=1,
        channels=t.Channels.ALL_CHANNELS,
    )

    app._in_flight_msg = None

    gateway = AsyncMock()
    ezsp_mock = ezsp.EZSP(device_config={})
    ezsp_mock._gw = gateway
    ezsp_mock._ezsp_version = ezsp_version
    ezsp_mock._protocol = ezsp.EZSP._BY_VERSION[ezsp_version](
        cb_handler=ezsp_mock.handle_callback,
        gateway=ezsp_mock._gw,
    )
    ezsp_mock.start_ezsp()

    ezsp_mock.connect = AsyncMock()
    ezsp_mock.disconnect = AsyncMock()
    ezsp_mock.startup_reset = AsyncMock()
    ezsp_mock.can_burn_userdata_custom_eui64 = AsyncMock(return_value=True)
    ezsp_mock.can_rewrite_custom_eui64 = AsyncMock(return_value=True)
    ezsp_mock.update_policies = AsyncMock()
    ezsp_mock.wait_for_stack_status = MagicMock()
    ezsp_mock.wait_for_stack_status.return_value.__enter__ = AsyncMock(
        return_value=t.EmberStatus.NETWORK_UP
    )
    ezsp_mock.customFrame = AsyncMock(
        return_value=[t.EmberStatus.LIBRARY_NOT_PRESENT, b""]
    )
    ezsp_mock.xncp_get_supported_firmware_features = AsyncMock(
        return_value=FirmwareFeatures.NONE
    )
    ezsp_mock._xncp_features = FirmwareFeatures.NONE

    if board_info:
        ezsp_mock.get_board_info = AsyncMock(
            return_value=("Mock Manufacturer", "Mock board", "Mock version")
        )
    else:
        ezsp_mock.get_board_info = AsyncMock(side_effect=EzspError("Not supported"))

    proto = ezsp_mock._protocol
    mock_ezsp_commands(proto)

    def form_network():
        proto.getNetworkParameters.return_value = [
            t.EmberStatus.SUCCESS,
            t.EmberNodeType.COORDINATOR,
            nwk_params,
        ]

    app.form_network = AsyncMock(side_effect=form_network)

    proto.initialize_network = AsyncMock(
        return_value=init, spec=proto.initialize_network
    )
    proto.write_nwk_frame_counter = AsyncMock(spec=proto.write_nwk_frame_counter)
    proto.write_aps_frame_counter = AsyncMock(spec=proto.write_aps_frame_counter)
    proto.send_broadcast = AsyncMock(
        spec=proto.send_broadcast, return_value=[t.sl_Status.OK, 0x12]
    )
    proto.write_link_keys = AsyncMock(spec=proto.write_link_keys)
    proto.write_child_data = AsyncMock(spec=proto.write_child_data)
    proto.add_transient_link_key = AsyncMock(
        return_value=t.sl_Status.OK, spec=proto.add_transient_link_key
    )

    proto.get_network_key = AsyncMock(
        return_value=zigpy.state.Key(
            key=t.KeyData(b"ActualNetworkKey"),
            tx_counter=t.uint32_t(0x12345678),
            rx_counter=t.uint32_t(0x00000000),
            seq=t.uint8_t(1),
            partner_ieee=t.EUI64.convert("ff:ff:ff:ff:ff:ff:ff:ff"),
        ),
        proto=proto.get_network_key,
    )

    proto.get_tc_link_key = AsyncMock(
        return_value=zigpy.state.Key(
            key=t.KeyData(b"thehashedlinkkey"),
            tx_counter=t.uint32_t(0x87654321),
            rx_counter=t.uint32_t(0x00000000),
            seq=t.uint8_t(0),
            partner_ieee=t.EUI64.convert("ff:ff:ff:ff:ff:ff:ff:ff"),
        ),
        proto=proto.get_tc_link_key,
    )

    proto.factory_reset = AsyncMock(proto=proto.factory_reset)
    proto.clear_gp_tables = AsyncMock(spec=proto.clear_gp_tables)
    proto.set_extended_timeout = AsyncMock(proto=proto.set_extended_timeout)

    proto.read_link_keys = MagicMock()
    proto.read_link_keys.return_value.__aiter__.return_value = [
        zigpy.state.Key(
            key=t.KeyData(b"test_link_key_01"),
            tx_counter=12345,
            rx_counter=67890,
            seq=1,
            partner_ieee=t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:11"),
        ),
        zigpy.state.Key(
            key=t.KeyData(b"test_link_key_02"),
            tx_counter=54321,
            rx_counter=98765,
            seq=2,
            partner_ieee=t.EUI64.convert("11:22:33:44:55:66:77:88"),
        ),
    ]

    proto.read_child_data = MagicMock()
    proto.read_child_data.return_value.__aiter__.return_value = [
        (
            0x1234,
            t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:11"),
            t.EmberNodeType.END_DEVICE,
        ),
        (
            0x5678,
            t.EUI64.convert("11:22:33:44:55:66:77:88"),
            t.EmberNodeType.END_DEVICE,
        ),
    ]

    proto.read_address_table = MagicMock()
    proto.read_address_table.return_value.__aiter__.return_value = [
        (0xABCD, t.EUI64.convert("ab:cd:00:11:22:33:44:55")),
        (0xDCBA, t.EUI64.convert("dc:ba:00:11:22:33:44:55")),
    ]

    if "getTokenData" in proto.COMMANDS:
        proto.getTokenData.return_value = GetTokenDataRsp(
            status=t.EmberStatus.ERR_FATAL
        )

    proto.addEndpoint.return_value = [t.EmberStatus.SUCCESS]
    proto.setManufacturerCode.return_value = [t.EmberStatus.SUCCESS]
    proto.setConfigurationValue.return_value = [t.EmberStatus.SUCCESS]
    proto.getNetworkParameters.return_value = [
        t.EmberStatus.SUCCESS,
        nwk_type,
        nwk_params,
    ]
    proto.startScan.return_value = [[c, 1] for c in range(11, 26 + 1)]
    proto.setPolicy.return_value = [t.EmberStatus.SUCCESS]
    proto.getMfgToken.return_value = (b"Some token\xff",)
    proto.getNodeId.return_value = [t.EmberNodeId(0x0000)]
    proto.getEui64.return_value = [ieee]
    proto.getValue.return_value = (0, b"\x01" * 6)
    proto.setValue.return_value = (t.EmberStatus.SUCCESS,)
    proto.readCounters.return_value = ([0x0000] * len(t.EmberCounterType),)

    async def mock_leave(*args, **kwargs):
        app._ezsp.handle_callback("stackStatusHandler", [t.EmberStatus.NETWORK_DOWN])
        return [t.EmberStatus.SUCCESS]

    proto.leaveNetwork.side_effect = mock_leave
    proto.getConfigurationValue.return_value = [t.EmberStatus.SUCCESS, 1]
    proto.networkState.return_value = [network_state]
    proto.setInitialSecurityState.return_value = [t.EmberStatus.SUCCESS]
    proto.formNetwork.return_value = [t.EmberStatus.SUCCESS]
    proto.getCurrentSecurityState.return_value = (
        t.EmberStatus.SUCCESS,
        t.EmberCurrentSecurityState(
            bitmask=(
                t.EmberCurrentSecurityBitmask.GLOBAL_LINK_KEY
                | t.EmberCurrentSecurityBitmask.HAVE_TRUST_CENTER_LINK_KEY
                | 224
            ),
            trustCenterLongAddress=ieee,
        ),
    )
    proto.getMulticastTableEntry.return_value = (
        t.EmberStatus.SUCCESS,
        t.EmberMulticastTableEntry(multicastId=0x0000, endpoint=0, networkIndex=0),
    )
    proto.setMulticastTableEntry.return_value = [t.EmberStatus.SUCCESS]
    proto.setConcentrator.return_value = [t.EmberStatus.SUCCESS]

    if ezsp_version >= 8:
        proto.setSourceRouteDiscoveryMode.return_value = [12345]

    return ezsp_mock


@contextlib.contextmanager
def mock_for_startup(
    app,
    ieee,
    nwk_type=t.EmberNodeType.COORDINATOR,
    auto_form=False,
    init=0,
    ezsp_version=4,
    board_info=True,
    network_state=t.EmberNetworkStatus.JOINED_NETWORK,
):
    ezsp_mock = _create_app_for_startup(
        app, nwk_type, ieee, auto_form, init, ezsp_version, board_info, network_state
    )

    with patch("bellows.ezsp.EZSP", return_value=ezsp_mock), patch(
        "zigpy.device.Device._initialize", new=AsyncMock()
    ):
        yield ezsp_mock


async def _test_startup(
    app,
    nwk_type,
    ieee,
    auto_form=False,
    init=0,
    ezsp_version=4,
    board_info=True,
    network_state=t.EmberNetworkStatus.JOINED_NETWORK,
):
    with mock_for_startup(
        app, ieee, nwk_type, auto_form, init, ezsp_version, board_info, network_state
    ) as ezsp_mock:
        await app.startup(auto_form=auto_form)

    assert ezsp_mock._protocol.addEndpoint.call_count >= 2


async def test_startup(app, ieee):
    await _test_startup(app, t.EmberNodeType.COORDINATOR, ieee)


async def test_startup_ezsp_ver7(app, ieee):
    app.state.counters["ezsp_counters"] = MagicMock()
    await _test_startup(app, t.EmberNodeType.COORDINATOR, ieee, ezsp_version=7)
    assert app.state.counters["ezsp_counters"].reset.call_count == 1


async def test_startup_ezsp_ver8(app, ieee):
    app.state.counters["ezsp_counters"] = MagicMock()
    ieee_1 = t.EUI64.convert("11:22:33:44:55:66:77:88")
    dev_1 = app.add_device(ieee_1, 0x1234)
    dev_1.relays = [
        t.EmberNodeId(0x2222),
    ]

    await _test_startup(app, t.EmberNodeType.COORDINATOR, ieee, ezsp_version=8)
    assert app.state.counters["ezsp_counters"].reset.call_count == 1


async def test_startup_no_status(app, ieee):
    """Test when NCP is not a coordinator and not auto forming."""
    with pytest.raises(zigpy.exceptions.NetworkNotFormed):
        await _test_startup(
            app, t.EmberNodeType.UNKNOWN_DEVICE, ieee, auto_form=False, init=1
        )


async def test_startup_status_not_joined(app, ieee):
    """Test when NCP is a coordinator but isn't a part of a network."""
    with pytest.raises(zigpy.exceptions.NetworkNotFormed):
        await _test_startup(
            app,
            t.EmberNodeType.COORDINATOR,
            ieee,
            auto_form=False,
            init=bellows.types.sl_Status.NOT_JOINED,
            network_state=t.EmberNetworkStatus.NO_NETWORK,
        )


async def test_startup_status_unknown(app, ieee):
    """Test when NCP is a coordinator but stack init fails."""
    with pytest.raises(zigpy.exceptions.ControllerException):
        await _test_startup(
            app,
            t.EmberNodeType.COORDINATOR,
            ieee,
            auto_form=False,
            init=bellows.types.sl_Status.FAIL,
            network_state=t.EmberNetworkStatus.NO_NETWORK,
        )


async def test_startup_no_status_form(app, ieee):
    """Test when NCP is not a coordinator but allow auto forming."""
    await _test_startup(
        app, t.EmberNodeType.UNKNOWN_NODE_TYPE, ieee, auto_form=True, init=1
    )


async def test_startup_end(app, ieee):
    """Test when NCP is a End Device and not auto forming."""
    with pytest.raises(zigpy.exceptions.NetworkNotFormed):
        await _test_startup(
            app, t.EmberNodeType.SLEEPY_END_DEVICE, ieee, auto_form=False
        )


async def test_startup_end_form(app, ieee):
    """Test when NCP is a End Device but allow auto forming."""
    await _test_startup(app, t.EmberNodeType.SLEEPY_END_DEVICE, ieee, auto_form=True)


async def test_startup_no_board_info(app, ieee, caplog):
    """Test when NCP does not support `get_board_info`."""
    with caplog.at_level(logging.INFO):
        await _test_startup(app, t.EmberNodeType.COORDINATOR, ieee, board_info=False)

    assert "EZSP Radio does not support getMfgToken command" in caplog.text


@pytest.fixture
def aps_frame():
    return t.EmberApsFrame(
        profileId=0x1234,
        clusterId=0x5678,
        sourceEndpoint=0x9A,
        destinationEndpoint=0xBC,
        options=t.EmberApsOption.APS_OPTION_NONE,
        groupId=0x0000,
        sequence=0xDE,
    )


def _handle_incoming_aps_frame(app, aps_frame, type):
    app.ezsp_callback_handler(
        "incomingMessageHandler",
        list(
            dict(
                type=type,
                apsFrame=aps_frame,
                lastHopLqi=123,
                lastHopRssi=-45,
                sender=0xABCD,
                bindingIndex=56,
                addressIndex=78,
                message=b"test message",
            ).values()
        ),
    )


@pytest.mark.parametrize(
    ("aps_options", "tx_options"),
    [
        (t.EmberApsOption.APS_OPTION_NONE, zigpy_t.TransmitOptions.NONE),
        (
            t.EmberApsOption.APS_OPTION_ENCRYPTION,
            zigpy_t.TransmitOptions.APS_Encryption,
        ),
    ],
)
def test_frame_handler_unicast(app, aps_frame, aps_options, tx_options):
    aps_frame.options = aps_options

    _handle_incoming_aps_frame(
        app, aps_frame, type=t.EmberIncomingMessageType.INCOMING_UNICAST
    )
    assert app.packet_received.call_count == 1

    packet = app.packet_received.mock_calls[0].args[0]
    assert packet.profile_id == 0x1234
    assert packet.cluster_id == 0x5678
    assert packet.src_ep == 0x9A
    assert packet.dst_ep == 0xBC
    assert packet.tsn == 0xDE
    assert packet.src.addr_mode == zigpy_t.AddrMode.NWK
    assert packet.src.address == 0xABCD
    assert packet.dst.addr_mode == zigpy_t.AddrMode.NWK
    assert packet.dst.address == app.state.node_info.nwk
    assert packet.data.serialize() == b"test message"
    assert packet.tx_options == tx_options
    assert packet.lqi == 123
    assert packet.rssi == -45

    assert (
        app.state.counters[bellows.zigbee.application.COUNTERS_CTRL][
            bellows.zigbee.application.COUNTER_RX_UNICAST
        ]
        == 1
    )


def test_frame_handler_broadcast(app, aps_frame):
    _handle_incoming_aps_frame(
        app, aps_frame, type=t.EmberIncomingMessageType.INCOMING_BROADCAST
    )
    assert app.packet_received.call_count == 1

    packet = app.packet_received.mock_calls[0].args[0]
    assert packet.profile_id == 0x1234
    assert packet.cluster_id == 0x5678
    assert packet.src_ep == 0x9A
    assert packet.dst_ep == 0xBC
    assert packet.tsn == 0xDE
    assert packet.src.addr_mode == zigpy_t.AddrMode.NWK
    assert packet.src.address == 0xABCD
    assert packet.dst.addr_mode == zigpy_t.AddrMode.Broadcast
    assert packet.dst.address == zigpy_t.BroadcastAddress.ALL_ROUTERS_AND_COORDINATOR
    assert packet.data.serialize() == b"test message"
    assert packet.lqi == 123
    assert packet.rssi == -45

    assert (
        app.state.counters[bellows.zigbee.application.COUNTERS_CTRL][
            bellows.zigbee.application.COUNTER_RX_BCAST
        ]
        == 1
    )


def test_frame_handler_multicast(app, aps_frame):
    aps_frame.groupId = 0xEF12
    _handle_incoming_aps_frame(
        app, aps_frame, type=t.EmberIncomingMessageType.INCOMING_MULTICAST
    )

    assert app.packet_received.call_count == 1

    packet = app.packet_received.mock_calls[0].args[0]
    assert packet.profile_id == 0x1234
    assert packet.cluster_id == 0x5678
    assert packet.src_ep == 0x9A
    assert packet.dst_ep == 0xBC
    assert packet.tsn == 0xDE
    assert packet.src.addr_mode == zigpy_t.AddrMode.NWK
    assert packet.src.address == 0xABCD
    assert packet.dst.addr_mode == zigpy_t.AddrMode.Group
    assert packet.dst.address == 0xEF12
    assert packet.data.serialize() == b"test message"
    assert packet.lqi == 123
    assert packet.rssi == -45

    assert (
        app.state.counters[bellows.zigbee.application.COUNTERS_CTRL][
            bellows.zigbee.application.COUNTER_RX_MCAST
        ]
        == 1
    )


def test_frame_handler_ignored(app, aps_frame):
    _handle_incoming_aps_frame(
        app, aps_frame, type=t.EmberIncomingMessageType.INCOMING_BROADCAST_LOOPBACK
    )
    assert app.packet_received.call_count == 0


@pytest.mark.parametrize(
    "msg_type",
    (
        t.EmberIncomingMessageType.INCOMING_BROADCAST,
        t.EmberIncomingMessageType.INCOMING_MULTICAST,
        t.EmberIncomingMessageType.INCOMING_UNICAST,
        0xFF,
    ),
)
async def test_send_failure(app, aps, ieee, msg_type):
    fut = app._pending_requests[(0xBEED, 254)] = asyncio.Future()
    app.ezsp_callback_handler(
        "messageSentHandler", [msg_type, 0xBEED, aps, 254, t.EmberStatus.SUCCESS, b""]
    )
    assert fut.result() == (t.sl_Status.OK, "message send success")


async def test_dup_send_failure(app, aps, ieee):
    fut = app._pending_requests[(0xBEED, 254)] = asyncio.Future()
    fut.set_result("Already set")

    app.ezsp_callback_handler(
        "messageSentHandler",
        [
            t.EmberIncomingMessageType.INCOMING_UNICAST,
            0xBEED,
            aps,
            254,
            sentinel.status,
            b"",
        ],
    )


def test_send_failure_unexpected(app, aps, ieee):
    app.ezsp_callback_handler(
        "messageSentHandler",
        [
            t.EmberIncomingMessageType.INCOMING_BROADCAST_LOOPBACK,
            0xBEED,
            aps,
            257,
            1,
            b"",
        ],
    )


async def test_send_success(app, aps, ieee):
    fut = app._pending_requests[(0xBEED, 253)] = asyncio.Future()
    app.ezsp_callback_handler(
        "messageSentHandler",
        [
            t.EmberIncomingMessageType.INCOMING_MULTICAST_LOOPBACK,
            0xBEED,
            aps,
            253,
            t.EmberStatus.SUCCESS,
            b"",
        ],
    )

    assert fut.result() == (t.sl_Status.OK, "message send success")


def test_unexpected_send_success(app, aps, ieee):
    app.ezsp_callback_handler(
        "messageSentHandler",
        [t.EmberIncomingMessageType.INCOMING_MULTICAST, 0xBEED, aps, 253, 0, b""],
    )


@pytest.mark.parametrize(
    "status, decision, joins, cleans_up_tclk",
    [
        # Only a secured rejoin proves the device holds the network key
        (
            t.EmberDeviceUpdate.STANDARD_SECURITY_SECURED_REJOIN,
            t.EmberJoinDecision.NO_ACTION,
            True,
            False,
        ),
        # Unsecured joins and rejoins are reported by the device's Device_annce
        (
            t.EmberDeviceUpdate.STANDARD_SECURITY_UNSECURED_JOIN,
            t.EmberJoinDecision.USE_PRECONFIGURED_KEY,
            False,
            True,
        ),
        (
            t.EmberDeviceUpdate.STANDARD_SECURITY_UNSECURED_REJOIN,
            t.EmberJoinDecision.USE_PRECONFIGURED_KEY,
            False,
            False,
        ),
        (
            t.EmberDeviceUpdate.STANDARD_SECURITY_UNSECURED_JOIN,
            t.EmberJoinDecision.DENY_JOIN,
            False,
            True,
        ),
        (
            t.EmberDeviceUpdate.STANDARD_SECURITY_UNSECURED_REJOIN,
            t.EmberJoinDecision.DENY_JOIN,
            False,
            False,
        ),
    ],
)
async def test_join_handler(app, ieee, status, decision, joins, cleans_up_tclk):
    # Calls device.initialize, leaks a task
    app.handle_join = MagicMock()
    app.cleanup_tc_link_key = AsyncMock()
    app.ezsp_callback_handler(
        "trustCenterJoinHandler", [1, ieee, status, decision, sentinel.parent]
    )
    await asyncio.sleep(0)

    assert ieee not in app.devices
    assert app.handle_join.mock_calls == [call(1, ieee, sentinel.parent)] * joins
    assert app.cleanup_tc_link_key.mock_calls == [call(ieee)] * cleans_up_tclk


def test_leave_handler(app, ieee):
    app.handle_join = MagicMock()
    app.devices[ieee] = MagicMock()
    app.ezsp_callback_handler(
        "trustCenterJoinHandler", [1, ieee, t.EmberDeviceUpdate.DEVICE_LEFT, None, None]
    )
    assert ieee in app.devices
    assert app.handle_join.call_count == 0


async def test_force_remove(app, ieee):
    app._ezsp._protocol.removeDevice.return_value = [t.EmberStatus.SUCCESS]
    dev = MagicMock()
    await app.force_remove(dev)


def test_sequence(app):
    for i in range(1000):
        seq = app.get_sequence()
        assert seq >= 0
        assert seq < 256


async def test_permit_ncp(app):
    app._ezsp._protocol.permitJoining.return_value = [t.EmberStatus.SUCCESS]
    await app.permit_ncp(60)
    assert app._ezsp._protocol.permitJoining.mock_calls == [call(60)]


POLICY_OPEN = call(
    policyId=t.EzspPolicyId.TRUST_CENTER_POLICY,
    decisionId=(
        t.EzspDecisionBitmask.ALLOW_JOINS
        | t.EzspDecisionBitmask.ALLOW_UNSECURED_REJOINS
    ),
)
POLICY_INSTALL_CODES_ONLY = call(
    policyId=t.EzspPolicyId.TRUST_CENTER_POLICY,
    decisionId=(
        t.EzspDecisionBitmask.ALLOW_JOINS
        | t.EzspDecisionBitmask.ALLOW_UNSECURED_REJOINS
        | t.EzspDecisionBitmask.JOINS_USE_INSTALL_CODE_KEY
    ),
)
POLICY_CLOSED = call(policyId=t.EzspPolicyId.TRUST_CENTER_POLICY, decisionId=0)


async def test_permit(app):
    proto = app._ezsp._protocol

    def check_trust_center_ready(*args, **kwargs):
        # The Trust Center must be ready before the network opens
        assert proto.add_transient_link_key.mock_calls == [
            call(ezsp.WILDCARD_EUI64, ezsp.WELL_KNOWN_LINK_KEY)
        ]
        assert proto.setPolicy.mock_calls == [POLICY_OPEN]

    with patch(
        "zigpy.application.ControllerApplication.permit",
        side_effect=check_trust_center_ready,
    ) as permit_mock:
        await app.permit(10)

    assert permit_mock.mock_calls == [call(10, None)]
    assert proto.clearTransientLinkKeys.mock_calls == [call()]

    with patch("zigpy.application.ControllerApplication.permit") as permit_mock:
        await app.permit(0)

    assert permit_mock.mock_calls == [call(0, None)]
    assert proto.clearTransientLinkKeys.mock_calls == [call(), call()]
    assert proto.setPolicy.mock_calls == [POLICY_OPEN, POLICY_CLOSED]


async def test_permit_window_grace(app):
    loop = asyncio.get_running_loop()

    with patch("zigpy.application.ControllerApplication.permit"):
        start = loop.time()
        await app.permit(60)
        first_close = app._join_window.timer.when() - start

        start = loop.time()
        await app.permit(30)
        extended_close = app._join_window.timer.when() - start

    # The window stays open a little longer than the network
    grace = bellows.zigbee.application.JOIN_WINDOW_GRACE_S
    assert grace > 0
    assert 60 + grace <= first_close < 60 + grace + 1
    assert 30 + grace <= extended_close < 30 + grace + 1

    # An explicit close has no grace
    with patch("zigpy.application.ControllerApplication.permit"):
        await app.permit(0)

    assert app._join_window is None


@patch("bellows.zigbee.application.JOIN_WINDOW_GRACE_S", 0)
async def test_permit_window_expires(app):
    proto = app._ezsp._protocol

    with patch("zigpy.application.ControllerApplication.permit"):
        await app.permit(0.01)
        await asyncio.wait([app._join_window.task])

    assert proto.clearTransientLinkKeys.mock_calls == [call(), call()]
    assert proto.setPolicy.mock_calls == [POLICY_OPEN, POLICY_CLOSED]

    # An expired window is reopened, not extended
    with patch("zigpy.application.ControllerApplication.permit"):
        await app.permit(10)

    assert proto.setPolicy.mock_calls == [POLICY_OPEN, POLICY_CLOSED, POLICY_OPEN]


@patch("bellows.zigbee.application.JOIN_WINDOW_GRACE_S", 0)
async def test_permit_extend(app):
    proto = app._ezsp._protocol

    with patch("zigpy.application.ControllerApplication.permit") as permit_mock:
        await app.permit(60)
        window = app._join_window
        await app.permit(0.01)

    # The open window is extended, joins are never rejected in between
    assert app._join_window is window
    assert permit_mock.mock_calls == [call(60, None), call(0.01, None)]
    assert proto.setPolicy.mock_calls == [POLICY_OPEN]

    # The NCP times out transient keys, so the extension imports them again in place
    assert proto.clearTransientLinkKeys.mock_calls == [call()]
    assert proto.add_transient_link_key.mock_calls == [
        call(ezsp.WILDCARD_EUI64, ezsp.WELL_KNOWN_LINK_KEY),
        call(ezsp.WILDCARD_EUI64, ezsp.WELL_KNOWN_LINK_KEY),
    ]

    # The window now closes on the timer of the last call
    await asyncio.wait([window.task])

    assert proto.clearTransientLinkKeys.mock_calls == [call(), call()]
    assert proto.setPolicy.mock_calls == [POLICY_OPEN, POLICY_CLOSED]


async def test_permit_extend_failure(app):
    proto = app._ezsp._protocol

    with patch("zigpy.application.ControllerApplication.permit") as permit_mock:
        await app.permit(60)
        window = app._join_window

        proto.add_transient_link_key.return_value = t.sl_Status.FAIL

        with pytest.raises(ControllerError):
            await app.permit(60)

    # The window is closed rather than left open without its keys or a timer
    assert app._join_window is None
    assert window.task.done()
    assert permit_mock.mock_calls == [call(60, None)]
    assert proto.add_transient_link_key.await_count == 3
    assert proto.clearTransientLinkKeys.mock_calls == [call(), call(), call()]
    assert proto.setPolicy.mock_calls == [POLICY_OPEN, POLICY_CLOSED]


async def test_permit_switch_link_keys(app, ieee):
    proto = app._ezsp._protocol
    key = zigpy_t.KeyData.convert("11:22:33:44:55:66:77:88:11:22:33:44:55:66:77:88")

    with patch("zigpy.application.ControllerApplication.permit"):
        await app.permit(60)
        await app.permit_with_link_key(ieee, key, 60)
        await app.permit_with_link_key(ieee, key, 60)

    # A window with other keys is replaced, one with the same keys is extended
    assert proto.setPolicy.mock_calls == [
        POLICY_OPEN,
        POLICY_CLOSED,
        POLICY_INSTALL_CODES_ONLY,
    ]

    # The extension adds the install code key again
    assert proto.add_transient_link_key.mock_calls == [
        call(ezsp.WILDCARD_EUI64, ezsp.WELL_KNOWN_LINK_KEY),
        call(ieee, key),
        call(ieee, key),
    ]

    with patch("zigpy.application.ControllerApplication.permit"):
        await app.permit(60)

    assert proto.setPolicy.mock_calls == [
        POLICY_OPEN,
        POLICY_CLOSED,
        POLICY_INSTALL_CODES_ONLY,
        POLICY_CLOSED,
        POLICY_OPEN,
    ]


async def test_permit_concurrent(app):
    proto = app._ezsp._protocol

    async def add_transient_link_key(ieee, key):
        # Let the other permit call run while this window is opening
        await asyncio.sleep(0)
        return t.sl_Status.OK

    proto.add_transient_link_key.side_effect = add_transient_link_key

    with patch("zigpy.application.ControllerApplication.permit") as permit_mock:
        await asyncio.gather(app.permit(60), app.permit(10))

    # The second call waits for the first window to open and then extends it
    assert permit_mock.mock_calls == [call(60, None), call(10, None)]
    assert proto.setPolicy.mock_calls == [POLICY_OPEN]

    with patch("zigpy.application.ControllerApplication.permit"):
        await app.permit(0)

    assert proto.setPolicy.mock_calls == [POLICY_OPEN, POLICY_CLOSED]


async def test_permit_with_link_key(app, ieee):
    proto = app._ezsp._protocol
    key = zigpy_t.KeyData.convert("11:22:33:44:55:66:77:88:11:22:33:44:55:66:77:88")

    with patch("zigpy.application.ControllerApplication.permit") as permit_mock:
        await app.permit_with_link_key(ieee, key, 60)

    assert permit_mock.mock_calls == [call(60)]
    assert proto.add_transient_link_key.mock_calls == [call(ieee, key)]
    assert proto.setPolicy.mock_calls == [POLICY_INSTALL_CODES_ONLY]

    # The policy is restored once the window closes
    with patch("zigpy.application.ControllerApplication.permit"):
        await app.permit(0)

    assert proto.clearTransientLinkKeys.mock_calls == [call(), call()]
    assert proto.setPolicy.mock_calls == [POLICY_INSTALL_CODES_ONLY, POLICY_CLOSED]


async def test_permit_with_link_key_failure(app, ieee):
    proto = app._ezsp._protocol
    proto.add_transient_link_key.return_value = t.sl_Status.FAIL

    with patch("zigpy.application.ControllerApplication.permit") as permit_mock:
        with pytest.raises(ControllerError):
            await app.permit_with_link_key(
                ieee,
                zigpy_t.KeyData.convert(
                    "11:22:33:44:55:66:77:88:11:22:33:44:55:66:77:88"
                ),
                60,
            )

    assert len(permit_mock.mock_calls) == 0
    assert proto.add_transient_link_key.await_count == 1

    # Joins were never allowed
    assert proto.clearTransientLinkKeys.mock_calls == [call(), call()]
    assert proto.setPolicy.mock_calls == [POLICY_CLOSED]


@pytest.fixture
def packet():
    return zigpy_t.ZigbeePacket(
        src=zigpy_t.AddrModeAddress(addr_mode=zigpy_t.AddrMode.NWK, address=0x0000),
        src_ep=0x12,
        dst=zigpy_t.AddrModeAddress(addr_mode=zigpy_t.AddrMode.NWK, address=0x1234),
        dst_ep=0x34,
        tsn=0x56,
        profile_id=0x7890,
        cluster_id=0xABCD,
        data=zigpy_t.SerializableBytes(b"some data"),
        tx_options=zigpy_t.TransmitOptions.ACK,
        radius=0,
    )


async def test_request_concurrency_duplicate_failure(
    make_app, packet: zigpy_t.ZigbeePacket
) -> None:
    def send_unicast(aps_frame, data, message_tag, nwk):
        asyncio.get_running_loop().call_soon(
            app.ezsp_callback_handler,
            "messageSentHandler",
            list(
                dict(
                    type=t.EmberOutgoingMessageType.OUTGOING_DIRECT,
                    indexOrDestination=0x1234,
                    apsFrame=aps_frame,
                    messageTag=message_tag,
                    status=bellows.types.sl_Status.OK,
                    message=b"",
                ).values()
            ),
        )

        return [bellows.types.sl_Status.OK, 0x12]

    # Increase the send timeout, CI is inconsistent with the default
    app = make_app({}, send_timeout=0.5)
    app._ezsp.send_unicast = AsyncMock(
        side_effect=send_unicast, spec=app._ezsp.send_unicast
    )

    await app.send_packet(packet)
    app._concurrent_requests_semaphore.max_concurrency = 10000
    results = await asyncio.gather(
        *(app.send_packet(packet) for _ in range(256 + 1)), return_exceptions=True
    )

    # The first 256 will work just fine
    assert results[:256] == [None] * 256

    # The 257th will fail, since the tag will wrap around back to 0
    assert isinstance(results[256], zigpy.exceptions.DeliveryError)
    assert "Packet with tag (0x1234, 2) is already pending, cannot send" in str(
        results[256]
    )


async def _test_send_packet_unicast(
    app,
    packet,
    *,
    status=bellows.types.sl_Status.OK,
    sent_handler_status=bellows.types.sl_Status.OK,
    options=(
        t.EmberApsOption.APS_OPTION_ENABLE_ROUTE_DISCOVERY
        | t.EmberApsOption.APS_OPTION_RETRY
    ),
):
    def send_unicast(*args, **kwargs):
        asyncio.get_running_loop().call_later(
            0.01,
            app.ezsp_callback_handler,
            "messageSentHandler",
            list(
                dict(
                    type=t.EmberOutgoingMessageType.OUTGOING_DIRECT,
                    indexOrDestination=0x1234,
                    apsFrame=sentinel.aps,
                    messageTag=MSG_TAG,
                    status=sent_handler_status,
                    message=b"",
                ).values()
            ),
        )

        return [status, 0x12]

    app._ezsp.send_unicast = AsyncMock(
        side_effect=send_unicast, spec=app._ezsp.send_unicast
    )
    app.get_sequence = MagicMock(return_value=MSG_TAG)

    await app.send_packet(packet)

    assert app._ezsp.send_unicast.mock_calls == [
        call(
            nwk=t.EmberNodeId(0x1234),
            aps_frame=t.EmberApsFrame(
                profileId=packet.profile_id,
                clusterId=packet.cluster_id,
                sourceEndpoint=packet.src_ep,
                destinationEndpoint=packet.dst_ep,
                options=options,
                groupId=0x0000,
                sequence=packet.tsn,
            ),
            message_tag=MSG_TAG,
            data=packet.data.serialize(),
        )
    ]

    assert len(app._pending_requests) == 0


async def test_send_packet_unicast(app, packet):
    await _test_send_packet_unicast(app, packet)


async def test_send_packet_unicast_not_running(app, packet):
    app.controller_event.clear()

    with pytest.raises(ControllerError):
        await _test_send_packet_unicast(app, packet)


async def test_send_packet_unicast_ieee_fallback(app, packet, caplog):
    ieee = zigpy_t.EUI64.convert("aa:bb:cc:dd:11:22:33:44")
    packet.dst = zigpy_t.AddrModeAddress(addr_mode=zigpy_t.AddrMode.IEEE, address=ieee)
    app.add_device(nwk=0x1234, ieee=ieee)

    with caplog.at_level(logging.WARNING):
        await _test_send_packet_unicast(app, packet)

    assert "IEEE addressing is not supported" in caplog.text


async def test_send_packet_unicast_ieee_no_fallback(app, packet, caplog):
    ieee = zigpy_t.EUI64.convert("aa:bb:cc:dd:11:22:33:44")
    packet.dst = zigpy_t.AddrModeAddress(addr_mode=zigpy_t.AddrMode.IEEE, address=ieee)

    with pytest.raises(ValueError):
        await _test_send_packet_unicast(app, packet)

    assert app._ezsp.send_unicast.call_count == 0


async def test_send_packet_unicast_source_route(make_app, packet):
    app = make_app({zigpy.config.CONF_SOURCE_ROUTING: True})
    app._ezsp._protocol.set_source_route = AsyncMock(
        return_value=t.sl_Status.OK, spec=app._ezsp._protocol.set_source_route
    )

    packet.source_route = [0x0001, 0x0002]
    await _test_send_packet_unicast(
        app,
        packet,
        options=(
            t.EmberApsOption.APS_OPTION_RETRY
            | t.EmberApsOption.APS_OPTION_ENABLE_ADDRESS_DISCOVERY
            | t.EmberApsOption.APS_OPTION_ENABLE_ROUTE_DISCOVERY
        ),
    )

    app._ezsp._protocol.set_source_route.assert_called_once_with(
        nwk=packet.dst.address,
        relays=[0x0001, 0x0002],
    )


async def test_send_packet_unicast_manual_source_route(make_app, packet):
    app = make_app(
        {
            zigpy.config.CONF_SOURCE_ROUTING: True,
            config.CONF_BELLOWS_CONFIG: {config.CONF_MANUAL_SOURCE_ROUTING: True},
        }
    )

    app._ezsp._xncp_features |= FirmwareFeatures.MANUAL_SOURCE_ROUTE

    app._ezsp.xncp_set_manual_source_route = AsyncMock(
        return_value=None, spec=app._ezsp.xncp_set_manual_source_route
    )

    packet.source_route = [0x0001, 0x0002]
    await _test_send_packet_unicast(
        app,
        packet,
        options=(
            t.EmberApsOption.APS_OPTION_RETRY
            | t.EmberApsOption.APS_OPTION_ENABLE_ADDRESS_DISCOVERY
            | t.EmberApsOption.APS_OPTION_ENABLE_ROUTE_DISCOVERY
        ),
    )

    app._ezsp.xncp_set_manual_source_route.assert_called_once_with(
        destination=packet.dst.address,
        route=[0x0001, 0x0002],
    )


async def _test_send_packet_unicast_combined(
    app,
    packet,
    *,
    status=bellows.types.sl_Status.OK,
    source_route=None,
    extended_timeout=None,
    options=(
        t.EmberApsOption.APS_OPTION_ENABLE_ROUTE_DISCOVERY
        | t.EmberApsOption.APS_OPTION_RETRY
    ),
):
    def xncp_send_unicast(*args, **kwargs):
        asyncio.get_running_loop().call_later(
            0.01,
            app.ezsp_callback_handler,
            "messageSentHandler",
            list(
                dict(
                    type=t.EmberOutgoingMessageType.OUTGOING_DIRECT,
                    indexOrDestination=0x1234,
                    apsFrame=sentinel.aps,
                    messageTag=MSG_TAG,
                    status=bellows.types.sl_Status.OK,
                    message=b"",
                ).values()
            ),
        )

        return [status, 0x12]

    app._ezsp.xncp_send_unicast = AsyncMock(
        side_effect=xncp_send_unicast, spec=app._ezsp.xncp_send_unicast
    )
    app.get_sequence = MagicMock(return_value=MSG_TAG)

    await app.send_packet(packet)

    flags = SendUnicastFlags.NONE

    if extended_timeout is not None:
        flags |= SendUnicastFlags.EXTENDED_TIMEOUT

    if source_route is not None:
        flags |= SendUnicastFlags.SOURCE_ROUTE

    assert app._ezsp.xncp_send_unicast.mock_calls == [
        call(
            SendUnicastReq(
                flags=flags,
                destination=t.EmberNodeId(0x1234),
                aps_frame=t.EmberApsFrame(
                    profileId=packet.profile_id,
                    clusterId=packet.cluster_id,
                    sourceEndpoint=packet.src_ep,
                    destinationEndpoint=packet.dst_ep,
                    options=options,
                    groupId=0x0000,
                    sequence=packet.tsn,
                ),
                message_tag=MSG_TAG,
                ieee=extended_timeout[0] if extended_timeout is not None else None,
                extended_timeout=(
                    extended_timeout[1] if extended_timeout is not None else None
                ),
                source_route=source_route,
                data=packet.data.serialize(),
            )
        )
    ]

    assert len(app._pending_requests) == 0


async def test_send_packet_unicast_combined(app, packet):
    app._ezsp._xncp_features |= FirmwareFeatures.COMBINED_SEND
    await _test_send_packet_unicast_combined(app, packet)


async def test_send_packet_unicast_combined_extended_timeout(app, ieee, packet):
    app._ezsp._xncp_features |= FirmwareFeatures.COMBINED_SEND
    app.add_device(nwk=packet.dst.address, ieee=ieee)

    # The APS ACK in the packet's tx_options disables the extended timeout
    await _test_send_packet_unicast_combined(
        app, packet, extended_timeout=(ieee, False)
    )


async def test_send_packet_unicast_combined_manual_source_route(make_app, packet):
    app = make_app(
        {
            zigpy.config.CONF_SOURCE_ROUTING: True,
            config.CONF_BELLOWS_CONFIG: {config.CONF_MANUAL_SOURCE_ROUTING: True},
        }
    )
    app._ezsp._xncp_features |= (
        FirmwareFeatures.COMBINED_SEND | FirmwareFeatures.MANUAL_SOURCE_ROUTE
    )

    packet.source_route = [0x0001, 0x0002]
    await _test_send_packet_unicast_combined(
        app,
        packet,
        source_route=[0x0001, 0x0002],
        options=(
            t.EmberApsOption.APS_OPTION_RETRY
            | t.EmberApsOption.APS_OPTION_ENABLE_ADDRESS_DISCOVERY
            | t.EmberApsOption.APS_OPTION_ENABLE_ROUTE_DISCOVERY
        ),
    )


async def test_send_packet_unicast_combined_native_source_route_fallback(
    make_app, packet
):
    # A native (non-manual) source route cannot be folded into the combined command
    app = make_app({zigpy.config.CONF_SOURCE_ROUTING: True})
    app._ezsp._xncp_features |= FirmwareFeatures.COMBINED_SEND
    app._ezsp._protocol.set_source_route = AsyncMock(
        return_value=t.sl_Status.OK, spec=app._ezsp._protocol.set_source_route
    )
    app._ezsp.xncp_send_unicast = AsyncMock(spec=app._ezsp.xncp_send_unicast)

    packet.source_route = [0x0001, 0x0002]
    await _test_send_packet_unicast(
        app,
        packet,
        options=(
            t.EmberApsOption.APS_OPTION_RETRY
            | t.EmberApsOption.APS_OPTION_ENABLE_ADDRESS_DISCOVERY
            | t.EmberApsOption.APS_OPTION_ENABLE_ROUTE_DISCOVERY
        ),
    )

    assert len(app._ezsp.xncp_send_unicast.mock_calls) == 0
    assert app._ezsp._protocol.set_source_route.mock_calls == [
        call(nwk=packet.dst.address, relays=[0x0001, 0x0002])
    ]


async def test_send_packet_unicast_combined_max_size(app, packet):
    # The largest payload that fits in a custom frame still uses the combined command
    app._ezsp._xncp_features |= FirmwareFeatures.COMBINED_SEND

    packet = packet.replace(
        data=zigpy_t.SerializableBytes(b"a" * MAX_COMBINED_SEND_DATA_LENGTH)
    )
    await _test_send_packet_unicast_combined(app, packet)


async def test_send_packet_unicast_combined_oversized_fallback(app, packet):
    # One byte more does not fit and falls back to the multi-command path
    app._ezsp._xncp_features |= FirmwareFeatures.COMBINED_SEND
    app._ezsp.xncp_send_unicast = AsyncMock(spec=app._ezsp.xncp_send_unicast)

    packet = packet.replace(
        data=zigpy_t.SerializableBytes(b"a" * (MAX_COMBINED_SEND_DATA_LENGTH + 1))
    )
    await _test_send_packet_unicast(app, packet)

    assert len(app._ezsp.xncp_send_unicast.mock_calls) == 0


async def test_send_packet_unicast_extended_timeout_with_acks(app, ieee, packet):
    app.add_device(nwk=packet.dst.address, ieee=ieee)

    asyncio.get_running_loop().call_later(
        0.1,
        app.ezsp_callback_handler,
        "incomingRouteRecordHandler",
        {
            "source": packet.dst.address,
            "sourceEui": ieee,
            "lastHopLqi": 123,
            "lastHopRssi": -60,
            "relayList": [0x1234],
        }.values(),
    )

    await _test_send_packet_unicast(
        app,
        packet.replace(
            extended_timeout=True,
            tx_options=zigpy.types.TransmitOptions.ACK,
        ),
    )

    # With APS ACK, we do not use extended timeouts
    assert app._ezsp._protocol.set_extended_timeout.mock_calls == [
        call(nwk=packet.dst.address, ieee=ieee, extended_timeout=False)
    ]


async def test_send_packet_unicast_extended_timeout_without_acks(app, ieee, packet):
    app.add_device(nwk=packet.dst.address, ieee=ieee)

    asyncio.get_running_loop().call_later(
        0.1,
        app.ezsp_callback_handler,
        "incomingRouteRecordHandler",
        {
            "source": packet.dst.address,
            "sourceEui": ieee,
            "lastHopLqi": 123,
            "lastHopRssi": -60,
            "relayList": [0x1234],
        }.values(),
    )

    await _test_send_packet_unicast(
        app,
        packet.replace(
            extended_timeout=True,
            tx_options=zigpy.types.TransmitOptions.NONE,
        ),
        options=t.EmberApsOption.APS_OPTION_ENABLE_ROUTE_DISCOVERY,
    )

    # Without APS ACKs, we can
    assert app._ezsp._protocol.set_extended_timeout.mock_calls == [
        call(nwk=packet.dst.address, ieee=ieee, extended_timeout=True)
    ]


async def test_send_packet_unicast_force_route_discovery(app, packet):
    await _test_send_packet_unicast(
        app,
        packet.replace(tx_options=zigpy.types.TransmitOptions.FORCE_ROUTE_DISCOVERY),
        options=(
            t.EmberApsOption.APS_OPTION_RETRY
            | t.EmberApsOption.APS_OPTION_FORCE_ROUTE_DISCOVERY
        ),
    )


async def test_send_packet_unicast_aps_encryption(app, packet):
    await _test_send_packet_unicast(
        app,
        packet.replace(
            tx_options=(
                zigpy.types.TransmitOptions.ACK
                | zigpy.types.TransmitOptions.APS_Encryption
            )
        ),
        options=(
            t.EmberApsOption.APS_OPTION_ENABLE_ROUTE_DISCOVERY
            | t.EmberApsOption.APS_OPTION_ENCRYPTION
            | t.EmberApsOption.APS_OPTION_RETRY
        ),
    )


async def test_send_packet_unicast_unexpected_failure(app, packet):
    with pytest.raises(zigpy.exceptions.DeliveryError):
        await _test_send_packet_unicast(app, packet, status=t.EmberStatus.ERR_FATAL)


async def test_send_packet_unicast_retries_failure(app, packet):
    with pytest.raises(zigpy.exceptions.DeliveryError):
        await _test_send_packet_unicast(
            app, packet, status=bellows.types.sl_Status.ALLOCATION_FAILED
        )


async def test_send_packet_unicast_delivery_failure_sent_handler(
    app: ControllerApplication, packet
) -> None:
    with pytest.raises(zigpy.exceptions.DeliveryError):
        await _test_send_packet_unicast(
            app,
            packet,
            status=t.EmberStatus.SUCCESS,
            sent_handler_status=t.EmberStatus.DELIVERY_FAILED,
        )


async def test_send_packet_unicast_routing_error(
    app: ControllerApplication, packet
) -> None:
    with pytest.raises(zigpy.exceptions.DeliveryError):
        await _test_send_packet_unicast(
            app,
            packet,
            status=t.EmberStatus.SUCCESS,
            sent_handler_status=t.EmberStatus.DELIVERY_FAILED,
        )


async def test_send_packet_unicast_concurrency(app, packet, monkeypatch):
    monkeypatch.setattr(bellows.zigbee.application, "MESSAGE_SEND_TIMEOUT_MAINS", 0.5)
    monkeypatch.setattr(bellows.zigbee.application, "MESSAGE_SEND_TIMEOUT_BATTERY", 0.5)

    app._concurrent_requests_semaphore.max_concurrency = 12

    max_concurrency = 0
    in_flight_requests = 0

    async def send_message_sent_reply(
        type, indexOrDestination, apsFrame, messageTag, message
    ):
        nonlocal max_concurrency, in_flight_requests

        max_concurrency = max(max_concurrency, in_flight_requests)
        in_flight_requests -= 1

        await asyncio.sleep(0.01)

        app.ezsp_callback_handler(
            "messageSentHandler",
            list(
                dict(
                    type=type,
                    indexOrDestination=indexOrDestination,
                    apsFrame=apsFrame,
                    messageTag=messageTag,
                    status=t.EmberStatus.SUCCESS,
                    message=b"",
                ).values()
            ),
        )

    async def send_unicast(nwk, aps_frame, message_tag, data):
        nonlocal max_concurrency, in_flight_requests

        in_flight_requests += 1
        max_concurrency = max(max_concurrency, in_flight_requests)

        asyncio.create_task(
            send_message_sent_reply(
                t.EmberOutgoingMessageType.OUTGOING_DIRECT,
                nwk,
                aps_frame,
                message_tag,
                data,
            )
        )

        return [bellows.types.sl_Status.OK, 0x12]

    app._ezsp.send_unicast = AsyncMock(side_effect=send_unicast)

    responses = await asyncio.gather(
        *[
            app.send_packet(packet.replace(priority=zigpy_t.PacketPriority.HIGH))
            for _ in range(100)
        ]
    )
    assert len(responses) == 100
    assert max_concurrency == 12
    assert in_flight_requests == 0


async def test_send_packet_broadcast(app, packet):
    packet.dst = zigpy_t.AddrModeAddress(
        addr_mode=zigpy_t.AddrMode.Broadcast, address=0xFFFE
    )
    packet.radius = 30

    app._ezsp.send_broadcast = AsyncMock(
        return_value=(bellows.types.named.sl_Status.OK, 0x12)
    )
    app.get_sequence = MagicMock(return_value=MSG_TAG)

    asyncio.get_running_loop().call_soon(
        app.ezsp_callback_handler,
        "messageSentHandler",
        list(
            dict(
                type=t.EmberOutgoingMessageType.OUTGOING_BROADCAST,
                indexOrDestination=0xFFFE,
                apsFrame=sentinel.aps,
                messageTag=MSG_TAG,
                status=t.EmberStatus.SUCCESS,
                message=b"",
            ).values()
        ),
    )

    await app.send_packet(packet)
    assert app._ezsp.send_broadcast.mock_calls == [
        call(
            address=bellows.types.named.BroadcastAddress(0xFFFE),
            aps_frame=t.EmberApsFrame(
                profileId=packet.profile_id,
                clusterId=packet.cluster_id,
                sourceEndpoint=packet.src_ep,
                destinationEndpoint=packet.dst_ep,
                options=t.EmberApsOption.APS_OPTION_ENABLE_ROUTE_DISCOVERY,
                groupId=0x0000,
                sequence=packet.tsn,
            ),
            radius=packet.radius,
            message_tag=MSG_TAG,
            aps_sequence=packet.tsn,
            data=b"some data",
            alias=None,
            alias_seq=None,
        )
    ]

    assert len(app._pending_requests) == 0


async def test_send_packet_broadcast_ignored_delivery_failure(app, packet):
    packet.dst = zigpy_t.AddrModeAddress(
        addr_mode=zigpy_t.AddrMode.Broadcast, address=0xFFFE
    )
    packet.radius = 30

    app.get_sequence = MagicMock(return_value=MSG_TAG)

    asyncio.get_running_loop().call_soon(
        app.ezsp_callback_handler,
        "messageSentHandler",
        list(
            dict(
                type=t.EmberOutgoingMessageType.OUTGOING_BROADCAST,
                indexOrDestination=0xFFFE,
                apsFrame=sentinel.aps,
                messageTag=MSG_TAG,
                status=t.EmberStatus.DELIVERY_FAILED,
                message=b"",
            ).values()
        ),
    )

    # Does not throw an error
    await app.send_packet(packet)

    assert app._ezsp.send_broadcast.mock_calls == [
        call(
            address=bellows.types.named.BroadcastAddress(0xFFFE),
            aps_frame=t.EmberApsFrame(
                profileId=packet.profile_id,
                clusterId=packet.cluster_id,
                sourceEndpoint=packet.src_ep,
                destinationEndpoint=packet.dst_ep,
                options=t.EmberApsOption.APS_OPTION_ENABLE_ROUTE_DISCOVERY,
                groupId=0x0000,
                sequence=packet.tsn,
            ),
            radius=packet.radius,
            message_tag=MSG_TAG,
            aps_sequence=packet.tsn,
            data=b"some data",
            alias=None,
            alias_seq=None,
        )
    ]

    assert len(app._pending_requests) == 0


async def test_send_packet_multicast(app, packet):
    packet.dst = zigpy_t.AddrModeAddress(
        addr_mode=zigpy_t.AddrMode.Group, address=0x1234
    )
    packet.radius = 5
    packet.non_member_radius = 6

    app._ezsp._protocol.send_multicast = AsyncMock(
        return_value=(bellows.types.sl_Status.OK, 0x12),
        spec=app._ezsp._protocol.send_multicast,
    )
    app.get_sequence = MagicMock(return_value=MSG_TAG)

    asyncio.get_running_loop().call_soon(
        app.ezsp_callback_handler,
        "messageSentHandler",
        list(
            dict(
                type=t.EmberOutgoingMessageType.OUTGOING_MULTICAST,
                indexOrDestination=0x1234,
                apsFrame=sentinel.aps,
                messageTag=MSG_TAG,
                status=t.EmberStatus.SUCCESS,
                message=b"",
            ).values()
        ),
    )

    await app.send_packet(packet)
    assert app._ezsp.send_multicast.mock_calls == [
        call(
            aps_frame=t.EmberApsFrame(
                profileId=packet.profile_id,
                clusterId=packet.cluster_id,
                sourceEndpoint=packet.src_ep,
                destinationEndpoint=packet.dst_ep,
                options=t.EmberApsOption.APS_OPTION_ENABLE_ROUTE_DISCOVERY,
                groupId=0x1234,
                sequence=packet.tsn,
            ),
            radius=packet.radius,
            non_member_radius=packet.non_member_radius,
            message_tag=MSG_TAG,
            data=b"some data",
            alias=None,
            alias_seq=None,
        )
    ]

    assert len(app._pending_requests) == 0


@pytest.mark.parametrize(
    ("dst", "send", "message_type", "aps_group"),
    [
        (
            zigpy_t.AddrModeAddress(
                addr_mode=zigpy_t.AddrMode.Broadcast, address=0xFFFD
            ),
            "send_broadcast",
            t.EmberOutgoingMessageType.OUTGOING_BROADCAST_WITH_ALIAS,
            0x0000,
        ),
        (
            zigpy_t.AddrModeAddress(addr_mode=zigpy_t.AddrMode.Group, address=0x1234),
            "send_multicast",
            t.EmberOutgoingMessageType.OUTGOING_MULTICAST_WITH_ALIAS,
            0x1234,
        ),
    ],
)
async def test_send_packet_with_alias(app, packet, dst, send, message_type, aps_group):
    """An aliased send uses the alias sequence number as the APS counter too."""
    packet.dst = dst
    packet.tx_options = zigpy_t.TransmitOptions.NONE
    packet.alias_src = zigpy_t.NWK(0xABCD)
    packet.alias_seq = zigpy_t.uint8_t(0x00)

    setattr(
        app._ezsp._protocol,
        send,
        AsyncMock(return_value=(bellows.types.sl_Status.OK, 0x12)),
    )
    app.get_sequence = MagicMock(return_value=MSG_TAG)

    asyncio.get_running_loop().call_soon(
        app.ezsp_callback_handler,
        "messageSentHandler",
        list(
            dict(
                type=message_type,
                indexOrDestination=dst.address,
                apsFrame=sentinel.aps,
                messageTag=MSG_TAG,
                status=t.EmberStatus.SUCCESS,
                message=b"",
            ).values()
        ),
    )

    await app.send_packet(packet)

    [sent] = getattr(app._ezsp, send).mock_calls
    assert sent.kwargs["alias"] == 0xABCD
    assert sent.kwargs["alias_seq"] == 0x00
    assert sent.kwargs["aps_frame"] == t.EmberApsFrame(
        profileId=packet.profile_id,
        clusterId=packet.cluster_id,
        sourceEndpoint=packet.src_ep,
        destinationEndpoint=packet.dst_ep,
        options=(
            t.EmberApsOption.APS_OPTION_ENABLE_ROUTE_DISCOVERY
            | t.EmberApsOption.APS_OPTION_USE_ALIAS_SEQUENCE_NUMBER
        ),
        groupId=aps_group,
        sequence=packet.tsn,
    )


async def test_send_packet_unicast_with_alias(app, packet):
    """Only broadcasts and multicasts can be sent as an alias."""
    packet.alias_src = zigpy_t.NWK(0xABCD)
    packet.alias_seq = zigpy_t.uint8_t(0x00)

    with pytest.raises(ValueError, match="alias"):
        await app.send_packet(packet)


def test_is_controller_running(app):
    ezsp_running = PropertyMock(return_value=False)
    with patch.object(type(app._ezsp), "is_ezsp_running", ezsp_running):
        app._ctrl_event.clear()
        assert app.is_controller_running is False
        app._ctrl_event.set()
        assert app.is_controller_running is False
        assert ezsp_running.call_count == 1

    ezsp_running = PropertyMock(return_value=True)
    with patch.object(type(app._ezsp), "is_ezsp_running", ezsp_running):
        app._ctrl_event.clear()
        assert app.is_controller_running is False
        app._ctrl_event.set()
        assert app.is_controller_running is True
        assert ezsp_running.call_count == 1


@pytest.mark.parametrize("ezsp_version", (4, 7))
async def test_watchdog(make_app, monkeypatch, ezsp_version):
    from bellows.zigbee import application

    app = make_app({}, ezsp_version=ezsp_version)

    monkeypatch.setattr(application.ControllerApplication, "_watchdog_period", 0.01)
    monkeypatch.setattr(application, "EZSP_COUNTERS_CLEAR_IN_WATCHDOG_PERIODS", 2)
    nop_success = 7

    async def nop_mock():
        nonlocal nop_success
        if nop_success:
            nop_success -= 1
            if nop_success % 3:
                raise EzspError
            else:
                return ([0] * 10,)
        raise TimeoutError

    app._ezsp._protocol.getValue.return_value = [t.EmberStatus.SUCCESS, b"\xFE"]
    app._ezsp._protocol.nop.side_effect = nop_mock
    app._ezsp._protocol.readCounters.side_effect = nop_mock
    app._ezsp._protocol.readAndClearCounters.side_effect = nop_mock
    app._ctrl_event.set()
    app.connection_lost = MagicMock()

    for i in range(nop_success):
        await app._watchdog_feed()

    # Fail four times in a row to exhaust the watchdog buffer
    await app._watchdog_feed()
    await app._watchdog_feed()
    await app._watchdog_feed()
    await app._watchdog_feed()

    # The last time will throw a real error
    with pytest.raises(TimeoutError):
        await app._watchdog_feed()

    if ezsp_version == 4:
        assert app._ezsp._protocol.nop.await_count > 4
    else:
        assert app._ezsp._protocol.readCounters.await_count >= 4


async def test_watchdog_counters(app, monkeypatch, caplog):
    from bellows.zigbee import application

    monkeypatch.setattr(application.ControllerApplication, "_watchdog_period", 0.01)
    nop_success = 3

    async def counters_mock():
        nonlocal nop_success
        if nop_success:
            nop_success -= 1
            if nop_success % 2:
                raise EzspError
            else:
                return ([0, 1, 2, 3],)
        raise TimeoutError

    app._ezsp._protocol.getValue = AsyncMock(
        return_value=[t.EmberStatus.SUCCESS, b"\xFE"]
    )
    app._ezsp._protocol.readCounters = AsyncMock(side_effect=counters_mock)
    app._ezsp._protocol.nop = AsyncMock(side_effect=EzspError)
    app._handle_reset_request = MagicMock()
    app._ctrl_event.set()

    caplog.set_level(logging.DEBUG, "bellows.zigbee.application")
    await app._watchdog_feed()
    assert app._ezsp._protocol.readCounters.await_count != 0
    assert app._ezsp._protocol.nop.await_count == 0

    # don't do counters on older firmwares
    app._ezsp._ezsp_version = 4
    app._ezsp._protocol.readCounters.reset_mock()
    await app._watchdog_feed()
    assert app._ezsp._protocol.readCounters.await_count == 0
    assert app._ezsp._protocol.nop.await_count != 0


async def test_ezsp_value_counter(app, monkeypatch):
    from bellows.zigbee import application

    monkeypatch.setattr(application.ControllerApplication, "_watchdog_period", 0.01)
    nop_success = 3

    async def counters_mock():
        nonlocal nop_success
        if nop_success:
            nop_success -= 1
            if nop_success % 2:
                raise EzspError
            else:
                return {t.EmberCounterType(i): v for i, v in enumerate([0, 1, 2, 3])}
        raise TimeoutError

    app._ezsp.read_counters = AsyncMock(side_effect=counters_mock)
    app._ezsp.nop = AsyncMock(side_effect=EzspError)
    app._ezsp.getValue = AsyncMock(
        return_value=(t.EzspStatus.ERROR_OUT_OF_MEMORY, b"\x20")
    )
    app._handle_reset_request = MagicMock()
    app._ctrl_event.set()

    await app._watchdog_feed()
    assert app._ezsp.read_counters.await_count != 0
    assert app._ezsp.nop.await_count == 0

    cnt = t.EmberCounterType
    assert (
        app.state.counters[application.COUNTERS_EZSP][
            cnt.COUNTER_MAC_RX_BROADCAST.name[8:]
        ]
        == 0
    )
    assert (
        app.state.counters[application.COUNTERS_EZSP][
            cnt.COUNTER_MAC_TX_BROADCAST.name[8:]
        ]
        == 1
    )
    assert (
        app.state.counters[application.COUNTERS_EZSP][
            cnt.COUNTER_MAC_RX_UNICAST.name[8:]
        ]
        == 2
    )
    assert (
        app.state.counters[application.COUNTERS_EZSP][
            cnt.COUNTER_MAC_TX_UNICAST_SUCCESS.name[8:]
        ]
        == 3
    )
    assert (
        app.state.counters[application.COUNTERS_EZSP].get(
            application.COUNTER_EZSP_BUFFERS
        )
        is None
    )
    assert (
        app.state.counters[application.COUNTERS_CTRL][application.COUNTER_WATCHDOG] == 0
    )

    # Ezsp Value success
    app._ezsp.getValue = AsyncMock(return_value=(t.EzspStatus.SUCCESS, b"\x20"))
    nop_success = 3
    await app._watchdog_feed()
    assert (
        app.state.counters[application.COUNTERS_EZSP][application.COUNTER_EZSP_BUFFERS]
        == 0x20
    )


async def test_shutdown(app):
    ezsp = app._ezsp

    await app.disconnect()
    assert app.controller_event.is_set() is False
    assert len(ezsp.disconnect.mock_calls) == 1


@pytest.fixture
def coordinator(app, ieee):
    dev = zigpy.device.Device(app, ieee, 0x0000)
    dev.endpoints[1] = bellows.zigbee.device.EZSPGroupEndpoint.from_descriptor(
        dev, 1, MagicMock()
    )
    dev.model = dev.endpoints[1].model
    dev.manufacturer = dev.endpoints[1].manufacturer

    return dev


async def test_ezsp_add_to_group(coordinator):
    coordinator.application._multicast = MagicMock()
    mc = coordinator.application._multicast
    mc.subscribe = AsyncMock(return_value=t.EmberStatus.SUCCESS)

    grp_id = 0x2345
    assert grp_id not in coordinator.endpoints[1].member_of
    ret = await coordinator.add_to_group(grp_id)
    assert ret is None
    assert mc.subscribe.call_count == 1
    assert mc.subscribe.call_args[0][0] == grp_id
    assert grp_id in coordinator.endpoints[1].member_of


async def test_ezsp_add_to_group_ep(coordinator):
    coordinator.application._multicast = MagicMock()
    mc = coordinator.application._multicast
    mc.subscribe = AsyncMock(return_value=t.EmberStatus.SUCCESS)

    grp_id = 0x2345
    assert grp_id not in coordinator.endpoints[1].member_of
    await coordinator.endpoints[1].add_to_group(grp_id)
    assert mc.subscribe.call_count == 1
    assert mc.subscribe.call_args[0][0] == grp_id
    assert grp_id in coordinator.endpoints[1].member_of

    mc.reset_mock()
    await coordinator.endpoints[1].add_to_group(grp_id)
    assert mc.subscribe.call_count == 0


async def test_ezsp_add_to_group_fail(coordinator):
    coordinator.application._multicast = MagicMock()
    mc = coordinator.application._multicast
    mc.subscribe = AsyncMock(return_value=t.EmberStatus.ERR_FATAL)

    grp_id = 0x2345
    assert grp_id not in coordinator.endpoints[1].member_of
    with pytest.raises(ValueError):
        await coordinator.add_to_group(grp_id)
    assert mc.subscribe.call_count == 1
    assert mc.subscribe.call_args[0][0] == grp_id
    assert grp_id not in coordinator.endpoints[1].member_of


async def test_ezsp_add_to_group_ep_fail(coordinator):
    coordinator.application._multicast = MagicMock()
    mc = coordinator.application._multicast
    mc.subscribe = AsyncMock(return_value=t.EmberStatus.ERR_FATAL)

    grp_id = 0x2345
    assert grp_id not in coordinator.endpoints[1].member_of
    with pytest.raises(ValueError):
        await coordinator.endpoints[1].add_to_group(grp_id)
    assert mc.subscribe.call_count == 1
    assert mc.subscribe.call_args[0][0] == grp_id
    assert grp_id not in coordinator.endpoints[1].member_of


async def test_ezsp_remove_from_group(coordinator):
    coordinator.application._multicast = MagicMock()
    mc = coordinator.application._multicast
    mc.unsubscribe = AsyncMock(return_value=t.EmberStatus.SUCCESS)

    grp_id = 0x2345
    grp = coordinator.application.groups.add_group(grp_id)
    grp.add_member(coordinator.endpoints[1])

    assert grp_id in coordinator.endpoints[1].member_of
    await coordinator.remove_from_group(grp_id)
    assert mc.unsubscribe.call_count == 1
    assert mc.unsubscribe.call_args[0][0] == grp_id
    assert grp_id not in coordinator.endpoints[1].member_of


async def test_ezsp_remove_from_group_ep(coordinator):
    coordinator.application._multicast = MagicMock()
    mc = coordinator.application._multicast
    mc.unsubscribe = AsyncMock(return_value=t.EmberStatus.SUCCESS)

    grp_id = 0x2345
    grp = coordinator.application.groups.add_group(grp_id)
    grp.add_member(coordinator.endpoints[1])

    assert grp_id in coordinator.endpoints[1].member_of
    await coordinator.endpoints[1].remove_from_group(grp_id)
    assert mc.unsubscribe.call_count == 1
    assert mc.unsubscribe.call_args[0][0] == grp_id
    assert grp_id not in coordinator.endpoints[1].member_of

    mc.reset_mock()
    await coordinator.endpoints[1].remove_from_group(grp_id)
    assert mc.subscribe.call_count == 0


async def test_ezsp_remove_from_group_fail(coordinator):
    coordinator.application._multicast = MagicMock()
    mc = coordinator.application._multicast
    mc.unsubscribe = AsyncMock(return_value=t.EmberStatus.ERR_FATAL)

    grp_id = 0x2345
    grp = coordinator.application.groups.add_group(grp_id)
    grp.add_member(coordinator.endpoints[1])

    assert grp_id in coordinator.endpoints[1].member_of

    with pytest.raises(ValueError):
        await coordinator.remove_from_group(grp_id)
    assert mc.unsubscribe.call_count == 1
    assert mc.unsubscribe.call_args[0][0] == grp_id


async def test_ezsp_remove_from_group_fail_ep(coordinator):
    coordinator.application._multicast = MagicMock()
    mc = coordinator.application._multicast
    mc.unsubscribe = AsyncMock(return_value=t.EmberStatus.ERR_FATAL)

    grp_id = 0x2345
    grp = coordinator.application.groups.add_group(grp_id)
    grp.add_member(coordinator.endpoints[1])

    assert grp_id in coordinator.endpoints[1].member_of

    with pytest.raises(ValueError):
        await coordinator.endpoints[1].remove_from_group(grp_id)

    assert mc.unsubscribe.call_count == 1
    assert mc.unsubscribe.call_args[0][0] == grp_id


def test_coordinator_model_manuf(coordinator):
    """Test we get coordinator manufacturer and model."""
    assert coordinator.endpoints[1].manufacturer
    assert coordinator.endpoints[1].model


def test_handle_route_record(app):
    """Test route record handling for an existing device."""
    app.handle_relays = MagicMock(spec_set=app.handle_relays)
    app.ezsp_callback_handler(
        "incomingRouteRecordHandler",
        [sentinel.nwk, sentinel.ieee, sentinel.lqi, sentinel.rssi, sentinel.relays],
    )
    app.handle_relays.assert_called_once_with(nwk=sentinel.nwk, relays=sentinel.relays)


def test_handle_route_error(app):
    """Test route error handler."""
    app.handle_relays = MagicMock(spec_set=app.handle_relays)
    app.ezsp_callback_handler(
        "incomingRouteErrorHandler", [sentinel.status, sentinel.nwk]
    )
    app.handle_relays.assert_not_called()


def test_handle_id_conflict(app, ieee):
    """Test handling of an ID conflict report."""
    nwk = t.EmberNodeId(0x1234)
    app.add_device(ieee, nwk)
    app.handle_leave = MagicMock()

    app.ezsp_callback_handler("idConflictHandler", [nwk + 1])
    assert app.handle_leave.call_count == 0

    app.ezsp_callback_handler("idConflictHandler", [nwk])
    assert app.handle_leave.call_count == 1
    assert app.handle_leave.call_args[0][0] == nwk


async def test_handle_no_such_device(app, ieee):
    """Test handling of an unknown device IEEE lookup."""

    app._ezsp.lookupEui64ByNodeId = AsyncMock()

    p1 = patch.object(
        app._ezsp,
        "lookupEui64ByNodeId",
        AsyncMock(return_value=(t.EmberStatus.ERR_FATAL, ieee)),
    )
    p2 = patch.object(app, "handle_join")
    with p1 as lookup_mock, p2 as handle_join_mock:
        await app._handle_no_such_device(sentinel.nwk)
        assert lookup_mock.mock_calls == [call(nodeId=sentinel.nwk)]
        assert handle_join_mock.call_count == 0

    p1 = patch.object(
        app._ezsp,
        "lookupEui64ByNodeId",
        AsyncMock(return_value=(t.EmberStatus.SUCCESS, sentinel.ieee)),
    )
    with p1 as lookup_mock, p2 as handle_join_mock:
        await app._handle_no_such_device(sentinel.nwk)
        assert lookup_mock.mock_calls == [call(nodeId=sentinel.nwk)]
        assert handle_join_mock.call_count == 1
        assert handle_join_mock.call_args[0][0] == sentinel.nwk
        assert handle_join_mock.call_args[0][1] == sentinel.ieee


async def test_cleanup_tc_link_key(app):
    """Test cleaning up tc link key."""
    ezsp = app._ezsp
    ezsp.findKeyTableEntry = AsyncMock(side_effect=((0xFF,), (sentinel.index,)))
    ezsp.eraseKeyTableEntry = AsyncMock(return_value=(0x00,))

    await app.cleanup_tc_link_key(sentinel.ieee)
    assert ezsp.findKeyTableEntry.mock_calls == [
        call(address=sentinel.ieee, linkKey=True)
    ]
    assert ezsp.eraseKeyTableEntry.await_count == 0
    assert ezsp.eraseKeyTableEntry.call_count == 0

    ezsp.findKeyTableEntry.reset_mock()
    await app.cleanup_tc_link_key(sentinel.ieee2)
    assert ezsp.findKeyTableEntry.mock_calls == [
        call(address=sentinel.ieee2, linkKey=True)
    ]
    assert ezsp.eraseKeyTableEntry.mock_calls == [call(index=sentinel.index)]


@patch("bellows.zigbee.application.MFG_ID_RESET_DELAY", new=0.01)
@pytest.mark.parametrize(
    "ieee, expected_mfg_id",
    (
        ("54:ef:44:00:00:00:00:11", 0x115F),
        ("04:cf:8c:00:00:00:00:11", 0x115F),
        ("01:22:33:00:00:00:00:11", None),
    ),
)
async def test_set_mfg_id(ieee, expected_mfg_id, app):
    """Test setting manufacturer id based on IEEE address."""

    app.handle_join = MagicMock()
    app.cleanup_tc_link_key = AsyncMock()

    app.ezsp_callback_handler(
        "trustCenterJoinHandler",
        [
            1,
            t.EUI64.convert(ieee),
            t.EmberDeviceUpdate.STANDARD_SECURITY_UNSECURED_JOIN,
            t.EmberJoinDecision.NO_ACTION,
            sentinel.parent,
        ],
    )
    # preempt
    app.ezsp_callback_handler(
        "trustCenterJoinHandler",
        [
            1,
            t.EUI64.convert(ieee),
            t.EmberDeviceUpdate.STANDARD_SECURITY_UNSECURED_JOIN,
            t.EmberJoinDecision.NO_ACTION,
            sentinel.parent,
        ],
    )
    await asyncio.sleep(0.20)
    if expected_mfg_id is not None:
        assert app._ezsp._protocol.setManufacturerCode.mock_calls == [
            call(code=expected_mfg_id),
            call(code=bellows.zigbee.application.DEFAULT_MFG_ID),
        ]
    else:
        assert app._ezsp._protocol.setManufacturerCode.mock_calls == []


async def test_ensure_network_running_joined(app):
    ezsp = app._ezsp

    # Make initialization take two attempts
    ezsp.initialize_network = AsyncMock(
        side_effect=[
            bellows.types.sl_Status.INVALID_PARAMETER,
            bellows.types.sl_Status.OK,
        ]
    )
    ezsp.networkState = AsyncMock(return_value=[t.EmberNetworkStatus.JOINED_NETWORK])

    rsp = await app._ensure_network_running()

    assert not rsp

    ezsp.initialize_network.assert_not_called()


async def test_ensure_network_running_not_joined_failure(app):
    ezsp = app._ezsp
    ezsp.networkState = AsyncMock(return_value=[t.EmberNetworkStatus.NO_NETWORK])
    ezsp.initialize_network = AsyncMock(
        return_value=bellows.types.sl_Status.INVALID_PARAMETER
    )

    with pytest.raises(zigpy.exceptions.ControllerException):
        await app._ensure_network_running()

    ezsp.networkState.assert_called_once()
    ezsp.initialize_network.assert_called_once()


async def test_ensure_network_running_not_joined_success(app):
    ezsp = app._ezsp
    ezsp.networkState = AsyncMock(return_value=[t.EmberNetworkStatus.NO_NETWORK])
    ezsp.initialize_network = AsyncMock(return_value=bellows.types.sl_Status.OK)

    rsp = await app._ensure_network_running()
    assert rsp

    ezsp.networkState.assert_called_once()
    ezsp.initialize_network.assert_called_once()


async def test_startup_coordinator_existing_groups_joined(app, ieee):
    """Coordinator joins groups loaded from the database."""
    with mock_for_startup(app, ieee):
        await app.connect()

        db_device = app.add_device(ieee, 0x0000)
        db_ep = db_device.add_endpoint(1)

        group = app.groups.add_group(0x1234, "Group Name", suppress_event=True)
        group.add_member(db_ep, suppress_event=True)

        await app.start_network()

    assert app._ezsp._protocol.setMulticastTableEntry.mock_calls == [
        call(
            0,
            t.EmberMulticastTableEntry(multicastId=0x1234, endpoint=1, networkIndex=0),
        )
    ]


async def test_startup_coordinator_xncp_wildcard_groups(app, ieee):
    """Coordinator ignores multicast workarounds with XNCP firmware."""
    with mock_for_startup(app, ieee) as ezsp:
        ezsp._xncp_features |= FirmwareFeatures.MEMBER_OF_ALL_GROUPS

        await app.connect()
        await app.start_network()

    # No multicast workarounds are present
    assert app._multicast is None
    assert not isinstance(app._device.endpoints[1], EZSPGroupEndpoint)


async def test_startup_new_coordinator_no_groups_joined(app, ieee):
    """Coordinator freshy added to the database has no groups to join."""
    with mock_for_startup(app, ieee):
        await app.connect()
        await app.start_network()

    assert app._ezsp._protocol.setMulticastTableEntry.mock_calls == []


@pytest.mark.parametrize(
    ("has_feature", "has_backup"),
    [
        (True, True),  # Feature available, backup exists - should restore
        (False, True),  # No feature, backup exists - should skip with log
        (True, False),  # Feature available, no backup - should be no-op
    ],
)
async def test_start_network_restores_route_table(
    app, ieee, has_feature: bool, has_backup: bool
) -> None:
    """Test route table restoration during startup."""
    backup = zigpy.backups.NetworkBackup(
        node_info=zigpy.state.NodeInfo(
            nwk=zigpy_t.NWK(0x0000),
            ieee=ieee,
            logical_type=zdo_t.LogicalType.Coordinator,
        ),
        network_info=zigpy.state.NetworkInfo(
            extended_pan_id=zigpy_t.ExtendedPanId.convert("aa:bb:cc:dd:ee:ff:aa:bb"),
            pan_id=zigpy_t.PanId(0x55AA),
            nwk_update_id=1,
            nwk_manager_id=zigpy_t.NWK(0x0000),
            channel=t.uint8_t(25),
            channel_mask=t.Channels.ALL_CHANNELS,
            security_level=t.uint8_t(1),
            tx_power=8,
            network_key=zigpy.state.Key(
                key=t.KeyData(b"ActualNetworkKey"),
                seq=1,
                tx_counter=0,
            ),
            tc_link_key=zigpy.state.Key(
                key=t.KeyData(b"ZigBeeAlliance09"),
                partner_ieee=ieee,
                tx_counter=0,
            ),
            key_table=[],
            children=[],
            nwk_addresses={},
            route_table={
                t.NWK(0x1234): t.NWK(0x5678),
                t.NWK(0xABCD): t.NWK(0xEF01),
            },
            stack_specific={},
            metadata={},
        ),
    )

    if has_backup:
        app.backups.add_backup(backup)

    with mock_for_startup(app, ieee) as ezsp:
        if has_feature:
            ezsp._xncp_features |= FirmwareFeatures.RESTORE_ROUTE_TABLE
            ezsp.xncp_set_route_table_entry = AsyncMock()

        await app.connect()
        await app.start_network()

        if has_feature and has_backup:
            # Should have called xncp_set_route_table_entry for each route
            assert ezsp.xncp_set_route_table_entry.mock_calls == [
                call(
                    index=0,
                    destination=t.NWK(0x1234),
                    next_hop=t.NWK(0x5678),
                    status=t.RouteRecordStatus.ACTIVE_AGE_2,
                    cost=0,
                ),
                call(
                    index=1,
                    destination=t.NWK(0xABCD),
                    next_hop=t.NWK(0xEF01),
                    status=t.RouteRecordStatus.ACTIVE_AGE_2,
                    cost=0,
                ),
            ]
        elif has_feature:
            # Has feature but no backup
            assert len(ezsp.xncp_set_route_table_entry.mock_calls) == 0


@pytest.mark.parametrize(
    ("concurrency_config", "chip_concurrency", "expected_concurrency"),
    [
        (None, 32, 32),  # Default config (None) uses chip
        (8, 16, 16),  # Default fallback (8) uses chip
        (16, 32, 16),  # Explicit config overrides chip
        (12, 32, 12),  # Low explicit config overrides chip
    ],
)
async def test_startup_concurrency_setting(
    app, ieee, concurrency_config, chip_concurrency, expected_concurrency
):
    """Test that adapter concurrency is set correctly based on configuration."""
    app._config[zigpy.config.CONF_MAX_CONCURRENT_REQUESTS] = concurrency_config

    with mock_for_startup(app, ieee) as ezsp:
        ezsp._xncp_features |= FirmwareFeatures.CHIP_INFO
        ezsp.get_default_adapter_concurrency = AsyncMock(return_value=chip_concurrency)
        ezsp.xncp_get_chip_info = AsyncMock(
            return_value=GetChipInfoRsp(ram_size=0, part_number="")
        )

        await app.connect()
        await app.start_network()

        assert (
            app._concurrent_requests_semaphore.max_concurrency == expected_concurrency
        )


@pytest.mark.parametrize(
    "scan_results",
    [
        # Normal
        [
            -39,
            -30,
            -26,
            -33,
            -23,
            -53,
            -42,
            -46,
            -69,
            -75,
            -49,
            -67,
            -57,
            -81,
            -29,
            -40,
        ],
        # Maximum
        [10] * (26 - 11 + 1),
        # Minimum
        [-200] * (26 - 11 + 1),
    ],
)
async def test_energy_scanning(app, scan_results):
    app._ezsp.startScan = AsyncMock(
        return_value=list(zip(range(11, 26 + 1), scan_results, strict=True))
    )

    results = await app.energy_scan(
        channels=t.Channels.ALL_CHANNELS,
        duration_exp=2,
        count=1,
    )

    assert len(app._ezsp.startScan.mock_calls) == 1

    assert set(results.keys()) == set(t.Channels.ALL_CHANNELS)
    assert all(0 <= v <= 255 for v in results.values())


async def test_energy_scanning_partial(app):
    app._ezsp.startScan = AsyncMock(
        side_effect=[
            [(11, 11), (12, 12), (13, 13), (14, 14), (15, 15), (16, 16)],
            [(17, 17)],  # Channel that doesn't exist
            [],
            [(18, 18), (19, 19), (20, 20)],
            [(18, 18), (19, 19), (20, 20)],  # Duplicate results
            [(21, 21), (22, 22), (23, 23), (24, 24), (25, 25), (26, 26)],
        ]
    )

    results = await app.energy_scan(
        channels=t.Channels.from_channel_list([11, 13, 14, 15, 20, 25, 26]),
        duration_exp=2,
        count=1,
    )

    assert len(app._ezsp.startScan.mock_calls) == 6
    assert set(results.keys()) == {11, 13, 14, 15, 20, 25, 26}
    assert results == {c: map_rssi_to_energy(c) for c in [11, 13, 14, 15, 20, 25, 26]}


async def test_connect_failure(app: ControllerApplication) -> None:
    """Test that a failure to connect propagates."""
    ezsp = app._ezsp
    app._ezsp.write_config = AsyncMock(side_effect=OSError())
    app._ezsp.connect = AsyncMock()
    app._ezsp = None

    with patch("bellows.ezsp.EZSP", return_value=ezsp):
        with pytest.raises(OSError):
            await app.connect()

    assert app._ezsp is None

    assert len(ezsp.disconnect.mock_calls) == 1


async def test_repair_tclk_partner_ieee(
    app: ControllerApplication, ieee: zigpy_t.EUI64
) -> None:
    """Test that EZSP is reset after repairing TCLK."""
    app._reset = AsyncMock()

    with mock_for_startup(app, ieee), patch(
        "bellows.zigbee.repairs.fix_invalid_tclk_partner_ieee",
        AsyncMock(return_value=False),
    ):
        await app.connect()
        await app.start_network()

    assert len(app._reset.mock_calls) == 0
    app._reset.reset_mock()

    with mock_for_startup(app, ieee), patch(
        "bellows.zigbee.repairs.fix_invalid_tclk_partner_ieee",
        AsyncMock(return_value=True),
    ):
        await app.start_network()

    assert len(app._reset.mock_calls) == 1


@pytest.fixture
def zigpy_backup() -> zigpy.backups.NetworkBackup:
    return zigpy.backups.NetworkBackup(
        node_info=zigpy.state.NodeInfo(
            nwk=zigpy_t.NWK(0x0000),
            ieee=t.EUI64.convert("07:06:05:04:03:02:01:00"),
            logical_type=zdo_t.LogicalType.Coordinator,
            model="Mock board",
            manufacturer="Mock Manufacturer",
            version="Mock version",
        ),
        network_info=zigpy.state.NetworkInfo(
            extended_pan_id=zigpy_t.ExtendedPanId.convert("aa:bb:cc:dd:ee:ff:aa:bb"),
            pan_id=zigpy_t.PanId(0x55AA),
            nwk_update_id=1,
            nwk_manager_id=zigpy_t.NWK(0x0000),
            channel=t.uint8_t(25),
            channel_mask=t.Channels.ALL_CHANNELS,
            security_level=t.uint8_t(1),
            tx_power=8,
            network_key=zigpy.state.Key(
                key=t.KeyData.convert(
                    "41:63:74:75:61:6c:4e:65:74:77:6f:72:6b:4b:65:79"
                ),
                seq=1,
                tx_counter=305419896,
            ),
            tc_link_key=zigpy.state.Key(
                key=t.KeyData(b"ZigBeeAlliance09"),
                partner_ieee=t.EUI64.convert("07:06:05:04:03:02:01:00"),
                tx_counter=2271560481,
            ),
            key_table=[
                zigpy.state.Key(
                    key=t.KeyData.convert(
                        "74:65:73:74:5f:6c:69:6e:6b:5f:6b:65:79:5f:30:31"
                    ),
                    tx_counter=12345,
                    rx_counter=67890,
                    seq=1,
                    partner_ieee=t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:11"),
                ),
                zigpy.state.Key(
                    key=t.KeyData.convert(
                        "74:65:73:74:5f:6c:69:6e:6b:5f:6b:65:79:5f:30:32"
                    ),
                    tx_counter=54321,
                    rx_counter=98765,
                    seq=2,
                    partner_ieee=t.EUI64.convert("11:22:33:44:55:66:77:88"),
                ),
            ],
            children=[
                t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:11"),
                t.EUI64.convert("11:22:33:44:55:66:77:88"),
            ],
            nwk_addresses={
                t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:11"): zigpy_t.NWK(0x1234),
                t.EUI64.convert("dc:ba:00:11:22:33:44:55"): zigpy_t.NWK(0xDCBA),
                t.EUI64.convert("ab:cd:00:11:22:33:44:55"): zigpy_t.NWK(0xABCD),
                t.EUI64.convert("11:22:33:44:55:66:77:88"): zigpy_t.NWK(0x5678),
            },
            route_table={
                zigpy_t.NWK(0x1234): zigpy_t.NWK(0x5678),
                zigpy_t.NWK(0xABCD): zigpy_t.NWK(0xDCBA),
            },
            stack_specific={"ezsp": {"hashed_tclk": b"thehashedlinkkey".hex()}},
            source=f"bellows@{importlib.metadata.version('bellows')}",
            metadata={
                "ezsp": {
                    "stack_version": 8,
                    "flow_control": "hardware",
                    "can_burn_userdata_custom_eui64": True,
                    "can_rewrite_custom_eui64": True,
                    "chip_info": None,
                },
                "ezspVersion": 8,
            },
        ),
    )


async def test_load_network_info(
    app: ControllerApplication,
    ieee: zigpy_t.EUI64,
    zigpy_backup: zigpy.backups.NetworkBackup,
) -> None:
    await app.load_network_info(load_devices=True)

    zigpy_backup.network_info.metadata["ezsp"]["flow_control"] = None
    zigpy_backup.network_info.route_table = {}

    assert app.state.node_info == zigpy_backup.node_info
    assert app.state.network_info == zigpy_backup.network_info


async def test_load_network_info_xncp_flow_control(
    app: ControllerApplication,
    ieee: zigpy_t.EUI64,
    zigpy_backup: zigpy.backups.NetworkBackup,
) -> None:
    app._ezsp._xncp_features |= FirmwareFeatures.FLOW_CONTROL_TYPE
    app._ezsp.xncp_get_flow_control_type = AsyncMock(
        return_value=FlowControlType.HARDWARE
    )

    await app.load_network_info(load_devices=True)

    zigpy_backup.network_info.route_table = {}

    assert app.state.node_info == zigpy_backup.node_info
    assert app.state.network_info == zigpy_backup.network_info


async def test_load_network_info_chip_info(
    app: ControllerApplication,
    ieee: zigpy_t.EUI64,
) -> None:
    """Test that chip info is included in network metadata when available."""
    app._ezsp._xncp_features |= FirmwareFeatures.CHIP_INFO
    expected_chip_info = GetChipInfoRsp(
        ram_size=262144, part_number="EFR32MG24A020F1536IM48"
    )
    app._ezsp.xncp_get_chip_info = AsyncMock(return_value=expected_chip_info)

    await app.load_network_info(load_devices=True)

    # Check that chip info is included in the metadata
    assert app.state.network_info.metadata["ezsp"]["chip_info"] == {
        "ram_size": 262144,
        "part_number": "EFR32MG24A020F1536IM48",
    }


async def test_load_network_info_route_table(
    app: ControllerApplication,
    ieee: zigpy_t.EUI64,
) -> None:
    """Test reading route table during load_network_info."""
    app._ezsp._xncp_features |= FirmwareFeatures.RESTORE_ROUTE_TABLE
    app._ezsp._protocol.getConfigurationValue.return_value = [t.EmberStatus.SUCCESS, 10]

    # Mock route table entries
    route_entries = [
        GetRouteTableEntryRsp(
            destination=t.NWK(0x1234),
            next_hop=t.NWK(0x5678),
            status=t.RouteRecordStatus.ACTIVE_AGE_2,
            cost=3,
        ),
        GetRouteTableEntryRsp(
            destination=t.NWK(0xABCD),
            next_hop=t.NWK(0xEF01),
            status=t.RouteRecordStatus.ACTIVE_AGE_1,
            cost=1,
        ),
        # Inactive entry - should be filtered out
        GetRouteTableEntryRsp(
            destination=t.NWK(0x2222),
            next_hop=t.NWK(0x3333),
            status=t.RouteRecordStatus.UNUSED,
            cost=5,
        ),
        # Invalid destination - should be filtered out
        GetRouteTableEntryRsp(
            destination=t.NWK(0xFFFF),
            next_hop=t.NWK(0x4444),
            status=t.RouteRecordStatus.ACTIVE_AGE_0,
            cost=2,
        ),
        # Invalid next_hop - should be filtered out
        GetRouteTableEntryRsp(
            destination=t.NWK(0x5555),
            next_hop=t.NWK(0xFFFF),
            status=t.RouteRecordStatus.ACTIVE_AGE_0,
            cost=2,
        ),
    ]

    call_count = 0

    async def mock_get_route_entry(index):
        nonlocal call_count

        if call_count >= len(route_entries):
            raise InvalidCommandError("No more entries")

        entry = route_entries[call_count]
        call_count += 1
        return entry

    app._ezsp.xncp_get_route_table_entry = AsyncMock(side_effect=mock_get_route_entry)

    await app.load_network_info(load_devices=True)

    # Only active entries with valid destination/next_hop should be in the route table
    assert app.state.network_info.route_table == {
        t.NWK(0x1234): t.NWK(0x5678),
        t.NWK(0xABCD): t.NWK(0xEF01),
    }

    # We stop reading routes if we read past the end
    assert len(app._ezsp.xncp_get_route_table_entry.mock_calls) == 6


async def test_write_network_info(
    app: ControllerApplication,
    ieee: zigpy_t.EUI64,
    zigpy_backup: zigpy.backups.NetworkBackup,
) -> None:
    with patch.object(app, "_reset"):
        await app.write_network_info(
            node_info=zigpy_backup.node_info,
            network_info=zigpy_backup.network_info,
        )

    assert app._ezsp._protocol.write_nwk_frame_counter.mock_calls == [
        call(zigpy_backup.network_info.network_key.tx_counter)
    ]
    assert app._ezsp._protocol.write_aps_frame_counter.mock_calls == [
        call(zigpy_backup.network_info.tc_link_key.tx_counter)
    ]
    assert app._ezsp._protocol.clear_gp_tables.mock_calls == [call()]
    assert app._ezsp._protocol.formNetwork.mock_calls == [
        call(
            parameters=t.EmberNetworkParameters(
                panId=zigpy_backup.network_info.pan_id,
                extendedPanId=zigpy_backup.network_info.extended_pan_id,
                radioTxPower=t.uint8_t(zigpy_backup.network_info.tx_power),
                radioChannel=zigpy_backup.network_info.channel,
                joinMethod=t.EmberJoinMethod.USE_MAC_ASSOCIATION,
                nwkManagerId=t.EmberNodeId(0x0000),
                nwkUpdateId=zigpy_backup.network_info.nwk_update_id,
                channels=zigpy_backup.network_info.channel_mask,
            )
        )
    ]


async def test_write_network_info_unsupported_tx_power(
    app: ControllerApplication,
    ieee: zigpy_t.EUI64,
    zigpy_backup: zigpy.backups.NetworkBackup,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that write_network_info falls back to DEFAULT_TX_POWER when rejected."""
    network_info = zigpy_backup.network_info.replace(tx_power=10)

    app._ezsp._protocol.formNetwork.side_effect = [
        [t.EmberStatus.PHY_INVALID_POWER],
        [t.EmberStatus.SUCCESS],
    ]

    with patch.object(app, "_reset"), caplog.at_level(logging.WARNING):
        await app.write_network_info(
            node_info=zigpy_backup.node_info,
            network_info=network_info,
        )

    assert "does not support TX power 10 dBm" in caplog.text
    assert "Unknown status" not in caplog.text

    assert [
        c.kwargs["parameters"].radioTxPower
        for c in app._ezsp._protocol.formNetwork.mock_calls
    ] == [10, DEFAULT_TX_POWER]


@pytest.mark.parametrize("tx_power", [DEFAULT_TX_POWER, None])
async def test_write_network_info_unsupported_default_tx_power(
    app: ControllerApplication,
    ieee: zigpy_t.EUI64,
    zigpy_backup: zigpy.backups.NetworkBackup,
    tx_power: int | None,
) -> None:
    """Test that write_network_info does not retry if the default is rejected."""
    network_info = zigpy_backup.network_info.replace(tx_power=tx_power)

    app._ezsp._protocol.formNetwork.return_value = [t.EmberStatus.PHY_INVALID_POWER]

    with patch.object(app, "_reset"), pytest.raises(InvalidTxPower):
        await app.write_network_info(
            node_info=zigpy_backup.node_info,
            network_info=network_info,
        )

    assert len(app._ezsp._protocol.formNetwork.mock_calls) == 1


async def test_write_network_info_formation_failure_no_retry(
    app: ControllerApplication,
    ieee: zigpy_t.EUI64,
    zigpy_backup: zigpy.backups.NetworkBackup,
) -> None:
    """Test that write_network_info only retries when the TX power is rejected."""
    network_info = zigpy_backup.network_info.replace(tx_power=10)

    app._ezsp._protocol.formNetwork.return_value = [t.EmberStatus.ERR_FATAL]

    with patch.object(app, "_reset"), pytest.raises(
        zigpy.exceptions.FormationFailure
    ) as exc_info:
        await app.write_network_info(
            node_info=zigpy_backup.node_info,
            network_info=network_info,
        )

    assert not isinstance(exc_info.value, InvalidTxPower)
    assert len(app._ezsp._protocol.formNetwork.mock_calls) == 1


async def test_write_network_info_with_none_tx_power(
    app: ControllerApplication,
    ieee: zigpy_t.EUI64,
    zigpy_backup: zigpy.backups.NetworkBackup,
) -> None:
    """Test that write_network_info uses DEFAULT_TX_POWER when tx_power is None."""
    network_info = zigpy_backup.network_info.replace(tx_power=None)

    with patch.object(app, "_reset"):
        await app.write_network_info(
            node_info=zigpy_backup.node_info,
            network_info=network_info,
        )

    # Verify formNetwork was called with DEFAULT_TX_POWER instead of None
    assert app._ezsp._protocol.formNetwork.mock_calls == [
        call(
            parameters=t.EmberNetworkParameters(
                panId=network_info.pan_id,
                extendedPanId=network_info.extended_pan_id,
                radioTxPower=DEFAULT_TX_POWER,
                radioChannel=network_info.channel,
                joinMethod=t.EmberJoinMethod.USE_MAC_ASSOCIATION,
                nwkManagerId=t.EmberNodeId(0x0000),
                nwkUpdateId=network_info.nwk_update_id,
                channels=network_info.channel_mask,
            )
        )
    ]


async def test_write_network_info_restores_route_table(
    app: ControllerApplication,
    ieee: zigpy_t.EUI64,
    zigpy_backup: zigpy.backups.NetworkBackup,
) -> None:
    """Test that write_network_info restores route table from backup."""
    app._ezsp._xncp_features |= FirmwareFeatures.RESTORE_ROUTE_TABLE
    app._ezsp.xncp_set_route_table_entry = AsyncMock()

    with patch.object(app, "_reset"):
        await app.write_network_info(
            node_info=zigpy_backup.node_info,
            network_info=zigpy_backup.network_info,
        )

    # Should have called xncp_set_route_table_entry for each route in backup
    assert len(app._ezsp.xncp_set_route_table_entry.mock_calls) == len(
        zigpy_backup.network_info.route_table
    )


async def test_write_network_info_restores_node_desc_mfg_codes(
    app: ControllerApplication,
    zigpy_backup: zigpy.backups.NetworkBackup,
) -> None:
    """Writing network settings resets the NCP, so its list is sent again."""
    table = FakeNodeDescTable()
    table.install(app._ezsp)
    app.add_device(AQARA_IEEE, 0x1111)
    app._node_desc_mfg_codes[t.NWK(0x1111)] = 0x115F

    with patch.object(app, "_reset"):
        await app.write_network_info(
            node_info=zigpy_backup.node_info,
            network_info=zigpy_backup.network_info,
        )

    await _node_desc_synced(app)
    assert table.entries == {0x1111: 0x115F}


@pytest.mark.parametrize(
    ("node_ieee", "current_eui64", "can_rewrite", "can_burn", "confirmation_flag"),
    [
        (
            zigpy_t.EUI64.UNKNOWN,
            t.EUI64.convert("00:01:02:03:04:05:06:07"),
            False,
            False,
            False,
        ),
        (
            t.EUI64.convert("00:01:02:03:04:05:06:07"),
            t.EUI64.convert("00:01:02:03:04:05:06:07"),
            False,
            False,
            False,
        ),
        (
            t.EUI64.convert("aa:aa:aa:aa:aa:aa:aa:aa"),
            t.EUI64.convert("00:01:02:03:04:05:06:07"),
            True,
            False,
            False,
        ),
        (
            t.EUI64.convert("aa:aa:aa:aa:aa:aa:aa:aa"),
            t.EUI64.convert("00:01:02:03:04:05:06:07"),
            False,
            True,
            True,
        ),
    ],
)
async def test_can_write_network_settings(
    app: ControllerApplication,
    zigpy_backup: zigpy.backups.NetworkBackup,
    node_ieee: t.EUI64,
    current_eui64: t.EUI64,
    can_rewrite: bool,
    can_burn: bool,
    confirmation_flag: bool,
) -> None:
    """Test `can_write_network_settings`."""
    app._ezsp.getEui64 = AsyncMock(return_value=[current_eui64])
    app._ezsp.can_rewrite_custom_eui64 = AsyncMock(return_value=can_rewrite)
    app._ezsp.can_burn_userdata_custom_eui64 = AsyncMock(return_value=can_burn)
    app._get_board_info = AsyncMock(
        return_value=("Mock board", "Mock Manufacturer", "Mock version")
    )

    node_info = zigpy_backup.node_info.replace(ieee=node_ieee)
    network_info = zigpy_backup.network_info

    if confirmation_flag:
        network_info = network_info.replace(
            stack_specific={
                "ezsp": {
                    **network_info.stack_specific.get("ezsp", {}),
                    "i_understand_i_can_update_eui64_only_once_and_i_still_want_to_do_it": True,
                }
            }
        )

    assert await app.can_write_network_settings(
        network_info=network_info,
        node_info=node_info,
    )


async def test_write_network_info_uses_write_custom_eui64(
    app: ControllerApplication,
    zigpy_backup: zigpy.backups.NetworkBackup,
) -> None:
    """Test that `write_network_info` uses `write_custom_eui64` correctly."""
    app._ezsp.can_rewrite_custom_eui64 = AsyncMock(return_value=True)
    app._ezsp.write_custom_eui64 = AsyncMock()

    different_ieee = t.EUI64.convert("aa:aa:aa:aa:aa:aa:aa:aa")
    node_info = zigpy_backup.node_info.replace(ieee=different_ieee)

    with patch.object(app, "_reset"):
        await app.write_network_info(
            node_info=node_info,
            network_info=zigpy_backup.network_info,
        )

    # Verify write_custom_eui64 was called without burn_into_userdata flag
    assert app._ezsp.write_custom_eui64.mock_calls == [call(different_ieee)]


async def test_network_scan(app: ControllerApplication) -> None:
    app._ezsp._protocol.startScan.return_value = [t.sl_Status.OK]

    def run_scan() -> None:
        app._ezsp._protocol._handle_callback(
            "networkFoundHandler",
            list(
                {
                    "networkFound": t.EmberZigbeeNetwork(
                        channel=11,
                        panId=zigpy_t.PanId(0x1D13),
                        extendedPanId=t.EUI64.convert("00:07:81:00:00:9a:8f:3b"),
                        allowingJoin=False,
                        stackProfile=2,
                        nwkUpdateId=0,
                    ),
                    "lastHopLqi": 152,
                    "lastHopRssi": -62,
                }.values()
            ),
        )
        app._ezsp._protocol._handle_callback(
            "networkFoundHandler",
            list(
                {
                    "networkFound": t.EmberZigbeeNetwork(
                        channel=11,
                        panId=zigpy_t.PanId(0x2857),
                        extendedPanId=t.EUI64.convert("00:07:81:00:00:9a:34:1b"),
                        allowingJoin=False,
                        stackProfile=2,
                        nwkUpdateId=0,
                    ),
                    "lastHopLqi": 136,
                    "lastHopRssi": -66,
                }.values()
            ),
        )
        app._ezsp._protocol._handle_callback(
            "scanCompleteHandler",
            list(
                {
                    "channel": 26,
                    "status": t.sl_Status.OK,
                }.values()
            ),
        )

    asyncio.get_running_loop().call_soon(run_scan)

    results = [
        beacon
        async for beacon in app.network_scan(
            channels=t.Channels.from_channel_list([11, 15, 26]), duration_exp=4
        )
    ]

    assert results == [
        zigpy_t.NetworkBeacon(
            pan_id=0x1D13,
            extended_pan_id=t.EUI64.convert("00:07:81:00:00:9a:8f:3b"),
            channel=11,
            permit_joining=False,
            stack_profile=2,
            nwk_update_id=0,
            lqi=152,
            src=None,
            rssi=-62,
            depth=None,
            router_capacity=None,
            device_capacity=None,
            protocol_version=None,
        ),
        zigpy_t.NetworkBeacon(
            pan_id=0x2857,
            extended_pan_id=t.EUI64.convert("00:07:81:00:00:9a:34:1b"),
            channel=11,
            permit_joining=False,
            stack_profile=2,
            nwk_update_id=0,
            lqi=136,
            src=None,
            rssi=-66,
            depth=None,
            router_capacity=None,
            device_capacity=None,
            protocol_version=None,
        ),
    ]


async def test_network_scan_failure(app: ControllerApplication) -> None:
    app._ezsp._protocol.startScan.return_value = [t.sl_Status.FAIL]

    with pytest.raises(zigpy.exceptions.ControllerException):
        async for beacon in app.network_scan(
            channels=t.Channels.from_channel_list([11, 15, 26]), duration_exp=4
        ):
            pass


async def test_packet_capture(app: ControllerApplication) -> None:
    app._ezsp._protocol.mfglibStart.return_value = [t.sl_Status.OK]
    app._ezsp._protocol.mfglibSetChannel.return_value = [t.sl_Status.OK]
    app._ezsp._protocol.mfglibEnd.return_value = [t.sl_Status.OK]

    async def receive_packets() -> None:
        app._ezsp._protocol._handle_callback(
            "mfglibRxHandler",
            list(
                {
                    "linkQuality": 150,
                    "rssi": -70,
                    "packetContents": b"packet 1\xAB\xCD",
                }.values()
            ),
        )

        await asyncio.sleep(0.5)

        app._ezsp._protocol._handle_callback(
            "mfglibRxHandler",
            list(
                {
                    "linkQuality": 200,
                    "rssi": -50,
                    "packetContents": b"packet 2\xAB\xCD",
                }.values()
            ),
        )

    task = asyncio.create_task(receive_packets())
    packets = []

    async for packet in app.packet_capture(channel=15):
        packets.append(packet)

        if len(packets) == 1:
            await app.packet_capture_change_channel(channel=20)
        elif len(packets) == 2:
            break

    assert packets == [
        zigpy_t.CapturedPacket(
            timestamp=packets[0].timestamp,
            rssi=-70,
            lqi=150,
            channel=15,
            data=b"packet 1",
        ),
        zigpy_t.CapturedPacket(
            timestamp=packets[1].timestamp,
            rssi=-50,
            lqi=200,
            channel=20,  # The second packet's channel was changed
            data=b"packet 2",
        ),
    ]

    await task
    await asyncio.sleep(0.1)

    assert app._ezsp._protocol.mfglibEnd.mock_calls == [call()]


async def test_packet_capture_failure(app: ControllerApplication) -> None:
    app._ezsp._protocol.mfglibStart.return_value = [t.sl_Status.FAIL]

    with pytest.raises(zigpy.exceptions.ControllerException):
        async for packet in app.packet_capture(channel=15):
            pass


async def test_migration_failure_eui64_overwrite_confirmation(
    app: ControllerApplication,
    zigpy_backup: zigpy.backups.NetworkBackup,
) -> None:
    app._ezsp.can_rewrite_custom_eui64 = AsyncMock(return_value=False)

    # Migration explicitly fails if we need to write the EUI64 but the adapter treats it
    # as a write-once operation
    with pytest.raises(
        zigpy.exceptions.DestructiveWriteNetworkSettings,
        match=(
            "Please upgrade your adapter firmware. The adapter IEEE address needs to be"
            " replaced and firmware 'Mock version' does not support writing it multiple"
            " times."
        ),
    ):
        with patch.object(app, "_reset"):
            await app.write_network_info(
                node_info=zigpy_backup.node_info.replace(
                    ieee=t.EUI64.convert("aa:aa:aa:aa:aa:aa:aa:aa")
                ),
                network_info=zigpy_backup.network_info,
            )

    # Even if we opt in, if the adapter doesn't support it, we can't do anything
    with patch.object(app, "_reset"), patch.object(
        app._ezsp, "write_custom_eui64", wraps=app._ezsp.write_custom_eui64
    ), patch.object(app._ezsp, "can_burn_userdata_custom_eui64", return_value=False):
        with pytest.raises(
            zigpy.exceptions.CannotWriteNetworkSettings,
            match=(
                "Please upgrade your adapter firmware. The adapter IEEE address has"
                " been overwritten and firmware 'Mock version' does not support writing"
                " it a second time."
            ),
        ):
            await app.write_network_info(
                node_info=zigpy_backup.node_info.replace(
                    ieee=t.EUI64.convert("aa:aa:aa:aa:aa:aa:aa:aa")
                ),
                network_info=zigpy_backup.network_info.replace(
                    stack_specific={
                        "ezsp": {
                            **zigpy_backup.network_info.stack_specific["ezsp"],
                            "i_understand_i_can_update_eui64_only_once_and_i_still_want_to_do_it": True,
                        }
                    }
                ),
            )

        assert app._ezsp.write_custom_eui64.mock_calls == []

    # It works if everything is correct
    with patch.object(app, "_reset"), patch.object(
        app._ezsp, "write_custom_eui64"
    ), patch.object(app._ezsp, "can_burn_userdata_custom_eui64", return_value=True):
        await app.write_network_info(
            node_info=zigpy_backup.node_info.replace(
                ieee=t.EUI64.convert("aa:aa:aa:aa:aa:aa:aa:aa")
            ),
            network_info=zigpy_backup.network_info.replace(
                stack_specific={
                    "ezsp": {
                        **zigpy_backup.network_info.stack_specific["ezsp"],
                        "i_understand_i_can_update_eui64_only_once_and_i_still_want_to_do_it": True,
                    }
                }
            ),
        )

        assert app._ezsp.write_custom_eui64.mock_calls == [
            call(t.EUI64.convert("aa:aa:aa:aa:aa:aa:aa:aa"), burn_into_userdata=True)
        ]


async def test_tx_power_with_xncp_feature(app: ControllerApplication) -> None:
    """Test TX power methods with XNCP TX_POWER_INFO feature."""
    app._ezsp._xncp_features |= FirmwareFeatures.TX_POWER_INFO
    app._ezsp.xncp_get_tx_power_info = AsyncMock(
        return_value=GetTxPowerInfoRsp(recommended_power_dbm=10, max_power_dbm=20)
    )

    assert await app.get_recommended_tx_power("US") == 10.0
    assert await app.get_maximum_tx_power("US") == 20.0


async def test_tx_power_without_xncp_feature(app: ControllerApplication) -> None:
    """Test TX power methods fall back to parent class without XNCP feature."""
    app._ezsp._xncp_features = FirmwareFeatures.NONE
    app._ezsp.xncp_get_tx_power_info = AsyncMock()

    app_cls = zigpy.application.ControllerApplication

    ezsp_rec_tx_power = await app.get_recommended_tx_power("US")
    base_rec_tx_power = await app_cls.get_recommended_tx_power(app, "US")
    assert ezsp_rec_tx_power == base_rec_tx_power

    ezsp_max_tx_power = await app.get_maximum_tx_power("US")
    base_max_tx_power = await app_cls.get_maximum_tx_power(app, "US")
    assert ezsp_max_tx_power == base_max_tx_power

    assert len(app._ezsp.xncp_get_tx_power_info.mock_calls) == 0


async def test_set_tx_power(app: ControllerApplication) -> None:
    """Test set_tx_power with float-to-int conversion and NVRAM persistence."""
    app._ezsp.setRadioPower = AsyncMock()

    with patch(
        "bellows.zigbee.repairs.update_tx_power", return_value=True
    ) as mock_update:
        result = await app.set_tx_power(12.7)

    assert result == 12.0
    assert app._ezsp.setRadioPower.mock_calls == [call(power=12)]
    assert mock_update.mock_calls == [call(app._ezsp, tx_power=12)]


async def test_multicast_group_subscription(app: ControllerApplication) -> None:
    """Test multicast group subscription APIs when there are no XNCP extensions."""
    app._ezsp._xncp_features = FirmwareFeatures.NONE

    app._multicast = Multicast(app._ezsp)
    await app._multicast._initialize()

    # Subscribe to a group
    await app.subscribe_to_multicast_group(0x1234)
    assert app._ezsp._protocol.setMulticastTableEntry.mock_calls == [
        call(
            0,
            t.EmberMulticastTableEntry(multicastId=0x1234, endpoint=1, networkIndex=0),
        )
    ]

    app._ezsp._protocol.setMulticastTableEntry.reset_mock()

    # Unsubscribe from a group
    await app.unsubscribe_from_multicast_group(0x1234)
    assert app._ezsp._protocol.setMulticastTableEntry.mock_calls == [
        call(
            0,
            t.EmberMulticastTableEntry(multicastId=0x1234, endpoint=0, networkIndex=0),
        )
    ]


async def test_multicast_group_subscription_xncp(app: ControllerApplication) -> None:
    """Test multicast group subscription APIs when XNCP extensions are available."""
    app._ezsp._xncp_features |= FirmwareFeatures.MEMBER_OF_ALL_GROUPS
    assert app._multicast is None

    # Subscribe to a group (no-op)
    await app.subscribe_to_multicast_group(0x1234)

    # Unsubscribe from a group (no-op)
    await app.unsubscribe_from_multicast_group(0x1234)

    # The multicast table was never touched
    assert len(app._ezsp._protocol.setMulticastTableEntry.mock_calls) == 0


@pytest.mark.parametrize(
    ("frame", "packet"),
    [
        # EnOcean PTM-216Z button press, protected but not processed by the NCP
        (
            "03da1b0043f4550143f45501d3020100001b000000696fd093d0ff0101",
            zigpy_t.ZigbeeGpPacket(
                application_id=zgp_t.ApplicationID.SrcID,
                src_id=zgp_t.SrcID(0x0155F443),
                ieee=None,
                endpoint=None,
                command_id=zgp_t.GPDCommandID.Press8BitVector,
                payload=zigpy_t.SerializableBytes(b"\x01"),
                frame_counter=27,
                security_level=zgp_t.SecurityLevel.FullFrameCounterAndMIC,
                # The NCP did no security processing so it has no key type to
                # report: the `1` it sends is the on-air `SecurityKey` bit, not
                # `NWKKey`
                security_key_type=None,
                security_status=zgp_t.SecurityStatus.Unprocessed,
                mic=0xD093D06F,
                auto_commissioning=False,
                rx_after_tx=False,
                individual_key=True,
                lqi=255,
                rssi=-58,
            ),
        ),
        # Moes 3-gang switch commissioning, unprotected: the NCP reports 0xFFFFFFFF
        # as the frame counter and the MAC sequence number takes its place
        (
            "06da700091e30d6d91e30d6dd300000000ffffffffe0ffffffffff2b0289f3b9acc88b1df3"
            "fe4e503c0be422f6f3530a9c4ed0700600007165726837706f78404750303030318d",
            zigpy_t.ZigbeeGpPacket(
                application_id=zgp_t.ApplicationID.SrcID,
                src_id=zgp_t.SrcID(0x6D0DE391),
                ieee=None,
                endpoint=None,
                command_id=zgp_t.GPDCommandID.CommissioningRequest,
                payload=zigpy_t.SerializableBytes(
                    bytes.fromhex(
                        "0289f3b9acc88b1df3fe4e503c0be422f6f3530a9c4ed07006000071657268"
                        "37706f78404750303030318d"
                    )
                ),
                frame_counter=0x70,
                security_level=zgp_t.SecurityLevel.NoSecurity,
                security_key_type=zgp_t.SecurityKeyType.NoKey,
                security_status=zgp_t.SecurityStatus.NoSecurity,
                mic=None,
                auto_commissioning=False,
                rx_after_tx=False,
                individual_key=None,
                lqi=255,
                rssi=-58,
            ),
        ),
    ],
)
def test_frame_handler_gp(
    app: ControllerApplication, frame: str, packet: zigpy_t.ZigbeeGpPacket
) -> None:
    """Test that an incoming GP frame is parsed into a `ZigbeeGpPacket`."""
    args, rest = t.deserialize_dict(
        bytes.fromhex(frame), COMMANDS_v19["gpepIncomingMessageHandler"][2]
    )
    assert not rest

    with patch.object(app, "gp_packet_received") as gp_packet_received:
        app.ezsp_callback_handler("gpepIncomingMessageHandler", list(args.values()))

    assert gp_packet_received.mock_calls == [call(packet)]


def test_frame_handler_gp_legacy_success(app: ControllerApplication) -> None:
    """A GPDF authenticated by a pre-EZSPv14 NCP is reported as `SUCCESS`."""
    # A captured EnOcean PTM-216Z frame, as the NCP reports it with a keyed proxy table
    # entry. Its status is changed from `UNPROCESSED` to `SUCCESS`.
    args, rest = t.deserialize_dict(
        bytes.fromhex("00d727004af455014af455010002010000270000006a9a5f2634ff0100"),
        COMMANDS_v13["gpepIncomingMessageHandler"][2],
    )
    assert not rest
    assert args["status"] == t.EmberStatus.SUCCESS

    with patch.object(app, "gp_packet_received") as gp_packet_received:
        app.ezsp_callback_handler("gpepIncomingMessageHandler", list(args.values()))

    assert gp_packet_received.mock_calls == [
        call(
            zigpy_t.ZigbeeGpPacket(
                application_id=zgp_t.ApplicationID.SrcID,
                src_id=zgp_t.SrcID(0x0155F44A),
                ieee=None,
                endpoint=None,
                command_id=zgp_t.GPDCommandID.Release8BitVector,
                payload=zigpy_t.SerializableBytes(b"\x00"),
                frame_counter=0x27,
                security_level=zgp_t.SecurityLevel.FullFrameCounterAndMIC,
                security_key_type=zgp_t.SecurityKeyType.NWKKey,
                security_status=zgp_t.SecurityStatus.SecuritySuccess,
                mic=None,
                auto_commissioning=False,
                rx_after_tx=False,
                individual_key=None,
                lqi=255,
                rssi=-64,
            )
        )
    ]


def test_frame_handler_gp_unprotected_device(app: ControllerApplication) -> None:
    """An unprotected GPDF reaches a GPD commissioned without security."""
    device = zigpy.device.GreenPowerDevice(
        app, application_id=zgp_t.ApplicationID.SrcID, src_id=zgp_t.SrcID(0x6D0DE391)
    )
    device.security_level = zgp_t.SecurityLevel.NoSecurity
    device.security_key_type = zgp_t.SecurityKeyType.NoKey
    app.devices[device.ieee] = device

    # The Moes 3-gang switch, now sending a toggle instead of a commissioning request
    args, rest = t.deserialize_dict(
        bytes.fromhex("06da700091e30d6d91e30d6dd300000000ffffffff22ffffffffff00"),
        COMMANDS_v19["gpepIncomingMessageHandler"][2],
    )
    assert not rest

    app.ezsp_callback_handler("gpepIncomingMessageHandler", list(args.values()))

    assert device.frame_counter == 0x70


def test_frame_handler_gp_security_failure(app: ControllerApplication) -> None:
    """A frame the NCP could not authenticate is dropped."""
    # The same EnOcean PTM-216Z frame, reported as an authentication failure
    frame = bytes.fromhex("07da1b0043f4550143f45501d3020100001b000000696fd093d0ff0101")
    args, rest = t.deserialize_dict(
        frame, COMMANDS_v19["gpepIncomingMessageHandler"][2]
    )
    assert not rest
    assert args["status"] == t.sl_GpStatus.AUTH_FAILURE

    with patch.object(app, "gp_packet_received") as gp_packet_received:
        app.ezsp_callback_handler("gpepIncomingMessageHandler", list(args.values()))

    assert len(gp_packet_received.mock_calls) == 0


GPD_IEEE = zigpy_t.EUI64.convert("00:11:22:33:44:55:66:77")


async def send_gpdf(
    app: ControllerApplication,
    target: zgp_t.SrcID | tuple[zigpy_t.EUI64, int] | None = zgp_t.SrcID(0x12345678),
    *,
    channel: int = 25,
    lifetime: timedelta = timedelta(seconds=20),
) -> None:
    await app.send_gpdf(
        target=target,
        command_id=zgp_t.GPDCommandID(0xFE),
        payload=b"\x00",
        channel=channel,
        lifetime=lifetime,
    )


@pytest.mark.parametrize(
    ("target", "addr"),
    [
        # The NCP reads the second copy of the SrcID
        (
            zgp_t.SrcID(0x12345678),
            t.EmberGpAddress(
                applicationId=zgp_t.ApplicationID.SrcID,
                source_id=zgp_t.SrcID(0x12345678),
                source_id_padding=0x12345678,
                endpoint=0,
            ),
        ),
        (
            (GPD_IEEE, 0x01),
            t.EmberGpAddress(
                applicationId=zgp_t.ApplicationID.IEEE,
                gpd_eui64=GPD_IEEE,
                endpoint=0x01,
            ),
        ),
        # A Maintenance frame is queued for SrcID 0
        (
            None,
            t.EmberGpAddress(
                applicationId=zgp_t.ApplicationID.SrcID,
                source_id=zgp_t.SrcID(0x00000000),
                source_id_padding=0,
                endpoint=0,
            ),
        ),
    ],
)
async def test_send_gpdf(
    app: ControllerApplication,
    target: zgp_t.SrcID | tuple[zigpy_t.EUI64, int] | None,
    addr: t.EmberGpAddress,
) -> None:
    """A GPDF is queued in the NCP and sent once the NCP reports it."""
    app.state.network_info.channel = 25
    app._ezsp.dGpSend = AsyncMock(return_value=[t.EmberStatus.SUCCESS])

    task = asyncio.create_task(send_gpdf(app, target))
    await asyncio.sleep(0.01)
    assert not task.done()

    # The NCP reports neither a status nor the handle
    app.ezsp_callback_handler("dGpSentHandler", [t.EmberStatus.SUCCESS, 0])
    await task

    assert app._ezsp.dGpSend.mock_calls == [
        call(
            action=True,
            useCca=False,
            addr=addr,
            gpdCommandId=zgp_t.GPDCommandID(0xFE),
            gpdAsdu=b"\x00",
            gpepHandle=0,
            gpTxQueueEntryLifetimeMs=20_000,
        )
    ]


async def test_send_gpdf_long_lifetime(app: ControllerApplication) -> None:
    """A lifetime longer than the NCP's field is clamped."""
    app.state.network_info.channel = 25
    app._ezsp.dGpSend = AsyncMock(return_value=[t.EmberStatus.SUCCESS])

    task = asyncio.create_task(send_gpdf(app, lifetime=timedelta(minutes=5)))
    await asyncio.sleep(0.01)
    app.ezsp_callback_handler("dGpSentHandler", [t.EmberStatus.SUCCESS, 0])
    await task

    [queue] = app._ezsp.dGpSend.mock_calls
    assert queue.kwargs["gpTxQueueEntryLifetimeMs"] == 0xFFFF


async def test_send_gpdf_one_at_a_time(app: ControllerApplication) -> None:
    """The NCP queues one GPDF for all GPDs, so a second one waits for the first."""
    app.state.network_info.channel = 25
    app._ezsp.dGpSend = AsyncMock(return_value=[t.EmberStatus.SUCCESS])

    first = asyncio.create_task(send_gpdf(app, zgp_t.SrcID(0x00000001)))
    second = asyncio.create_task(send_gpdf(app, zgp_t.SrcID(0x00000002)))
    await asyncio.sleep(0.01)
    assert len(app._ezsp.dGpSend.mock_calls) == 1

    app.ezsp_callback_handler("dGpSentHandler", [t.EmberStatus.SUCCESS, 0])
    await first
    await asyncio.sleep(0.01)
    assert len(app._ezsp.dGpSend.mock_calls) == 2
    assert not second.done()

    app.ezsp_callback_handler("dGpSentHandler", [t.EmberStatus.SUCCESS, 0])
    await second


async def test_send_gpdf_expired(app: ControllerApplication) -> None:
    """The NCP never expires a GPDF, so it is removed once its lifetime is up."""
    app.state.network_info.channel = 25
    app._ezsp.dGpSend = AsyncMock(return_value=[t.EmberStatus.SUCCESS])

    with pytest.raises(zigpy.exceptions.DeliveryError, match="expired"):
        await send_gpdf(app, lifetime=timedelta(milliseconds=10))

    [_, removal] = app._ezsp.dGpSend.mock_calls
    assert removal.kwargs["action"] is False
    assert removal.kwargs["addr"].source_id == 0x12345678


async def test_send_gpdf_sent_while_expiring(app: ControllerApplication) -> None:
    """A GPDF the NCP no longer holds when it expires is sent shortly after."""
    app.state.network_info.channel = 25
    app._ezsp.dGpSend = AsyncMock(
        side_effect=[
            [t.EmberStatus.SUCCESS],
            [t.EmberStatus.ERR_FATAL],
            [t.EmberStatus.SUCCESS],
        ]
    )

    asyncio.get_running_loop().call_later(
        0.05, app.ezsp_callback_handler, "dGpSentHandler", [t.EmberStatus.SUCCESS, 0]
    )
    await send_gpdf(app, lifetime=timedelta(milliseconds=10))

    # The report did not complete the next GPDF
    task = asyncio.create_task(send_gpdf(app))
    await asyncio.sleep(0.1)
    assert not task.done()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_send_gpdf_dropped_while_expiring(app: ControllerApplication) -> None:
    """A GPDF the NCP took from its queue but never reported was dropped."""
    app.state.network_info.channel = 25
    app._ezsp.dGpSend = AsyncMock(
        side_effect=[[t.EmberStatus.SUCCESS], [t.EmberStatus.ERR_FATAL]]
    )

    with (
        patch("bellows.zigbee.application.GPDF_SENT_GRACE_S", 0.01),
        pytest.raises(zigpy.exceptions.DeliveryError, match="dropped"),
    ):
        await send_gpdf(app, lifetime=timedelta(milliseconds=10))


async def test_send_gpdf_not_queued(app: ControllerApplication) -> None:
    app.state.network_info.channel = 25
    app._ezsp.dGpSend = AsyncMock(return_value=[t.EmberStatus.ERR_FATAL])

    with pytest.raises(zigpy.exceptions.DeliveryError, match="Failed to queue"):
        await send_gpdf(app)


async def test_send_gpdf_other_channel(app: ControllerApplication) -> None:
    """The NCP cannot send a GPDF off the operational channel."""
    app.state.network_info.channel = 25
    app._ezsp.dGpSend = AsyncMock()

    with pytest.raises(zigpy.exceptions.DeliveryError, match="channel 15"):
        await send_gpdf(app, channel=15)

    assert len(app._ezsp.dGpSend.mock_calls) == 0


def test_gpdf_sent_without_pending(app: ControllerApplication) -> None:
    """A GPDF sent after it was given up on is ignored."""
    app.ezsp_callback_handler("dGpSentHandler", [t.EmberStatus.SUCCESS, 0])


AQARA_IEEE = t.EUI64.convert("54:ef:44:00:00:00:00:01")
XIAOMI_IEEE = t.EUI64.convert("04:cf:8c:00:00:00:00:02")
OTHER_IEEE = t.EUI64.convert("01:22:33:00:00:00:00:03")


class FakeNodeDescTable:
    """The firmware's list of devices answered with their own manufacturer code."""

    def __init__(self, size: int = 128) -> None:
        self.size = size
        self.full_status = XncpStatus.SL_STATUS_FULL
        self.entries: dict[int, int] = {}
        self.set_failures: list[Exception] = []
        self.clear_failures: list[Exception] = []
        self.clear_all_failures: list[Exception] = []

    def install(self, ezsp) -> None:
        ezsp._xncp_features |= FirmwareFeatures.NODE_DESC_MFG_CODE
        ezsp.xncp_set_node_desc_mfg_code = AsyncMock(side_effect=self.set)
        ezsp.xncp_clear_node_desc_mfg_code = AsyncMock(side_effect=self.clear)
        ezsp.xncp_clear_all_node_desc_mfg_codes = AsyncMock(side_effect=self.clear_all)

    async def set(self, nwk: int, manufacturer_code: int) -> None:
        await asyncio.sleep(0)

        if self.set_failures:
            raise self.set_failures.pop(0)

        if nwk not in self.entries and len(self.entries) >= self.size:
            raise XncpStatusError("XNCP response error", status=self.full_status)

        self.entries[nwk] = manufacturer_code

    async def clear(self, nwk: int) -> None:
        await asyncio.sleep(0)

        if self.clear_failures:
            raise self.clear_failures.pop(0)

        self.entries.pop(nwk, None)

    async def clear_all(self) -> None:
        await asyncio.sleep(0)

        if self.clear_all_failures:
            raise self.clear_all_failures.pop(0)

        self.entries.clear()


async def _node_desc_synced(app: ControllerApplication) -> None:
    while (task := app._node_desc_mfg_codes_task) is not None and not task.done():
        await task


@pytest.fixture
def node_desc_app(app: ControllerApplication):
    """An app with firmware that answers Node_Desc_req per device."""
    table = FakeNodeDescTable()
    table.install(app._ezsp)
    app.node_desc_table = table

    # Joins go through zigpy, without initializing the devices
    with (
        patch.object(zigpy.device.ZigbeeDevice, "schedule_initialize"),
        patch.object(zigpy.device.ZigbeeDevice, "schedule_group_membership_scan"),
    ):
        yield app


@pytest.mark.parametrize("has_feature", [True, False])
async def test_startup_node_desc_mfg_codes(app, ieee, has_feature):
    """The firmware is told which devices to answer with their own code."""
    app.add_device(AQARA_IEEE, 0x1111)
    app.add_device(XIAOMI_IEEE, 0x2222)
    app.add_device(OTHER_IEEE, 0x3333)
    table = FakeNodeDescTable()
    table.entries[0x4444] = 0x115F  # Left over from before a network restart

    with mock_for_startup(app, ieee) as ezsp:
        ezsp.xncp_set_node_desc_mfg_code = AsyncMock()

        if has_feature:
            table.install(ezsp)

        await app.connect()
        await app.start_network()
        await _node_desc_synced(app)

    if has_feature:
        assert table.entries == {0x1111: 0x115F, 0x2222: 0x115F}
        assert app._node_desc_mfg_codes == table.entries

        # Later syncs only send differences
        app._sync_node_desc_mfg_codes()
        await _node_desc_synced(app)
        assert len(ezsp.xncp_clear_all_node_desc_mfg_codes.mock_calls) == 1
        assert len(ezsp.xncp_set_node_desc_mfg_code.mock_calls) == 2
    else:
        assert ezsp.xncp_set_node_desc_mfg_code.mock_calls == []
        assert app._node_desc_mfg_codes == {}


async def test_startup_node_desc_mfg_codes_clear_fails(app, ieee, caplog):
    """The old list is cleared before anything is set, retrying until it works."""
    app.add_device(AQARA_IEEE, 0x1111)
    table = FakeNodeDescTable()
    table.entries[0x4444] = 0x115F
    table.clear_all_failures = [TimeoutError(), TimeoutError()]

    with mock_for_startup(app, ieee) as ezsp:
        table.install(ezsp)
        await app.connect()

        with caplog.at_level(logging.WARNING):
            await app.start_network()
            await _node_desc_synced(app)
            app._sync_node_desc_mfg_codes()
            await _node_desc_synced(app)

        assert table.entries == {0x4444: 0x115F}
        assert caplog.text.count("Failed to clear the manufacturer codes") == 1

        app._sync_node_desc_mfg_codes()
        await _node_desc_synced(app)

    assert table.entries == {0x1111: 0x115F}


async def test_node_desc_mfg_codes_join_move_leave(node_desc_app):
    """An entry follows its device's address and goes when the device leaves."""
    app = node_desc_app
    table = app.node_desc_table

    app.handle_join(0x1111, AQARA_IEEE, 0x0000)
    app.handle_join(0x3333, OTHER_IEEE, 0x0000)
    await _node_desc_synced(app)
    assert table.entries == {0x1111: 0x115F}

    app.handle_join(0x2222, AQARA_IEEE, 0x0000)
    await _node_desc_synced(app)
    assert table.entries == {0x2222: 0x115F}

    app.handle_leave(0x2222, AQARA_IEEE)
    await _node_desc_synced(app)
    assert table.entries == {}

    # Rejoining lists it again
    app.handle_join(0x2222, AQARA_IEEE, 0x0000)
    await _node_desc_synced(app)
    assert table.entries == {0x2222: 0x115F}
    assert app._node_desc_mfg_codes == table.entries


async def test_node_desc_mfg_codes_changes_during_sync(node_desc_app):
    """Changes made while the firmware is being updated are not lost."""
    app = node_desc_app
    table = app.node_desc_table

    app.handle_join(0x1111, AQARA_IEEE, 0x0000)
    app.handle_join(0x2222, XIAOMI_IEEE, 0x0000)
    await asyncio.sleep(0)
    app.handle_join(0x5555, AQARA_IEEE, 0x0000)
    app.handle_leave(0x2222, XIAOMI_IEEE)
    await _node_desc_synced(app)

    assert table.entries == {0x5555: 0x115F}
    assert app._node_desc_mfg_codes == table.entries


async def test_node_desc_mfg_codes_address_reused(node_desc_app):
    """An address taken over by another device is no longer answered with the code."""
    app = node_desc_app
    table = app.node_desc_table

    app.handle_join(0x1111, AQARA_IEEE, 0x0000)
    await _node_desc_synced(app)

    # The Aqara device left without telling us and its address was given out again
    app.handle_join(0x1111, OTHER_IEEE, 0x0000)
    await _node_desc_synced(app)
    assert table.entries == {}

    # Packets from the address being attributed to the stale device change nothing
    app.get_device(AQARA_IEEE).last_seen = time.time() + 10
    app.handle_join(0x2222, XIAOMI_IEEE, 0x0000)
    await _node_desc_synced(app)
    assert table.entries == {0x2222: 0x115F}

    # And the other way around
    other2_ieee = t.EUI64.convert("01:22:33:00:00:00:00:04")
    app.handle_join(0x2222, other2_ieee, 0x0000)
    app.handle_join(0x2222, XIAOMI_IEEE, 0x0000)
    app.get_device(other2_ieee).last_seen = time.time() + 10
    app._sync_node_desc_mfg_codes()
    await _node_desc_synced(app)
    assert table.entries == {0x2222: 0x115F}


async def test_node_desc_mfg_codes_address_unknown_owner(node_desc_app):
    """Without an announcement since startup, an Aqara device at the address counts."""
    app = node_desc_app
    table = app.node_desc_table

    app.add_device(OTHER_IEEE, 0x1111)
    app.add_device(AQARA_IEEE, 0x1111)
    app._sync_node_desc_mfg_codes()
    await _node_desc_synced(app)

    assert table.entries == {0x1111: 0x115F}


async def test_node_desc_mfg_codes_ignored(node_desc_app):
    """Announcements zigpy ignores, and invalid addresses, change nothing."""
    app = node_desc_app
    table = app.node_desc_table

    app.handle_join(0x1111, AQARA_IEEE, 0x0000)
    await _node_desc_synced(app)

    # Not a Zigbee device
    app.devices[XIAOMI_IEEE] = MagicMock(nwk=0x2222, ieee=XIAOMI_IEEE)

    # A Green Power sink announcing an alias at the device's address
    app.handle_join(0x1111, t.EUI64.convert("ff:ff:ff:ff:ff:ff:ff:ff"), 0x0000)
    # An Aqara device announcing a broadcast address
    app.handle_join(0xFFFD, t.EUI64.convert("54:ef:44:00:00:00:00:04"), 0x0000)
    await _node_desc_synced(app)

    assert table.entries == {0x1111: 0x115F}


async def test_node_desc_mfg_codes_removed(node_desc_app):
    """A device removed without leaving is dropped with the next change."""
    app = node_desc_app
    table = app.node_desc_table

    app.handle_join(0x1111, AQARA_IEEE, 0x0000)
    await _node_desc_synced(app)

    app.devices.pop(AQARA_IEEE)
    app._ezsp.nop = AsyncMock()

    with patch.object(type(app._ezsp), "ezsp_version", PropertyMock(return_value=4)):
        await app._watchdog_feed()

    await _node_desc_synced(app)

    assert table.entries == {}


async def test_node_desc_mfg_codes_retry(node_desc_app):
    """Failed updates are retried."""
    app = node_desc_app
    table = app.node_desc_table

    app.handle_join(0x1111, AQARA_IEEE, 0x0000)
    await _node_desc_synced(app)

    table.clear_failures.append(TimeoutError())
    table.set_failures.append(
        XncpStatusError("XNCP response error", status=XncpStatus.SL_STATUS_NOT_FOUND)
    )

    app.handle_join(0x2222, AQARA_IEEE, 0x0000)
    await _node_desc_synced(app)
    assert table.entries == {0x1111: 0x115F}

    # The next sync, at the latest from the watchdog
    app._sync_node_desc_mfg_codes()
    await _node_desc_synced(app)

    assert table.entries == {0x2222: 0x115F}
    assert app._node_desc_mfg_codes == table.entries


@pytest.mark.parametrize(
    "status", [XncpStatus.SL_STATUS_FULL, XncpStatus.EMBER_TABLE_FULL]
)
async def test_node_desc_mfg_codes_full(node_desc_app, caplog, status):
    """A full list is logged once, and filled again when an entry is cleared."""
    app = node_desc_app
    table = app.node_desc_table
    table.size = 1
    table.full_status = status

    with caplog.at_level(logging.WARNING):
        app.handle_join(0x1111, AQARA_IEEE, 0x0000)
        app.handle_join(0x2222, XIAOMI_IEEE, 0x0000)
        app.get_device(AQARA_IEEE).last_seen = 100
        app.get_device(XIAOMI_IEEE).last_seen = 200
        await _node_desc_synced(app)

        app._sync_node_desc_mfg_codes()
        await _node_desc_synced(app)

    # The device seen last is listed
    assert caplog.text.count("is full") == 1
    assert table.entries == {0x2222: 0x115F}
    assert app._node_desc_mfg_codes_task.done()

    app.handle_leave(0x2222, XIAOMI_IEEE)
    await _node_desc_synced(app)
    assert table.entries == {0x1111: 0x115F}


async def test_node_desc_mfg_codes_newest_first(node_desc_app):
    """With a full list, the devices seen last are listed."""
    app = node_desc_app
    table = app.node_desc_table
    table.size = 1

    app.add_device(AQARA_IEEE, 0x1111).last_seen = 100
    app.add_device(XIAOMI_IEEE, 0x2222).last_seen = 200
    app._sync_node_desc_mfg_codes()
    await _node_desc_synced(app)

    assert table.entries == {0x2222: 0x115F}


async def test_node_desc_mfg_codes_unknown_outcome(node_desc_app):
    """An entry the firmware may have set despite an error is cleared later."""
    app = node_desc_app
    table = app.node_desc_table

    async def set_then_time_out(nwk: int, manufacturer_code: int) -> None:
        table.entries[nwk] = manufacturer_code
        raise TimeoutError()

    app._ezsp.xncp_set_node_desc_mfg_code.side_effect = set_then_time_out

    app.handle_join(0x1111, AQARA_IEEE, 0x0000)
    await _node_desc_synced(app)
    assert app._node_desc_mfg_codes == {0x1111: None}

    app.handle_leave(0x1111, AQARA_IEEE)
    await _node_desc_synced(app)

    assert table.entries == {}
    assert app._node_desc_mfg_codes == {}


async def test_node_desc_mfg_codes_restart_running(node_desc_app):
    """A sync still running when the network restarts is replaced."""
    app = node_desc_app
    table = app.node_desc_table
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_set(nwk: int, manufacturer_code: int) -> None:
        started.set()
        await release.wait()
        table.entries[nwk] = manufacturer_code

    app._ezsp.xncp_set_node_desc_mfg_code.side_effect = slow_set
    app.handle_join(0x1111, AQARA_IEEE, 0x0000)
    await started.wait()

    app._ezsp.xncp_set_node_desc_mfg_code.side_effect = table.set
    await app._restore_node_desc_mfg_codes()
    await _node_desc_synced(app)

    assert table.entries == {0x1111: 0x115F}
    assert app._node_desc_mfg_codes == {0x1111: 0x115F}


async def test_node_desc_mfg_codes_retry_timer(node_desc_app):
    """Failures are retried without the watchdog too, with one timer at a time."""
    app = node_desc_app
    table = app.node_desc_table
    table.set_failures = [TimeoutError(), TimeoutError()]

    with patch("bellows.zigbee.application.NODE_DESC_MFG_CODE_RETRY_DELAY", 0):
        loop = asyncio.get_running_loop()

        with patch.object(loop, "call_later", wraps=loop.call_later) as call_later:
            app.handle_join(0x1111, AQARA_IEEE, 0x0000)
            await asyncio.sleep(0)
            app.handle_join(0x1111, AQARA_IEEE, 0x0000)
            await _node_desc_synced(app)

        assert len(call_later.mock_calls) == 1
        assert table.entries == {}

        await asyncio.sleep(0)
        await _node_desc_synced(app)

    assert table.entries == {0x1111: 0x115F}


async def test_node_desc_mfg_codes_disconnect(node_desc_app):
    """Disconnecting cancels a pending retry."""
    app = node_desc_app
    app.node_desc_table.set_failures.append(TimeoutError())

    app.handle_join(0x1111, AQARA_IEEE, 0x0000)
    await _node_desc_synced(app)
    retry = app._node_desc_mfg_codes_retry
    assert retry is not None

    await app.disconnect()
    assert retry.cancelled()
    assert app._node_desc_mfg_codes_retry is None


async def test_node_desc_mfg_codes_disconnect_during_sync(node_desc_app):
    """A sync still running when disconnecting stops and schedules no retry."""
    app = node_desc_app
    started = asyncio.Event()

    async def failing_set(nwk: int, manufacturer_code: int) -> None:
        started.set()
        await asyncio.sleep(0)
        raise TimeoutError()

    app._ezsp.xncp_set_node_desc_mfg_code.side_effect = failing_set
    app.handle_join(0x1111, AQARA_IEEE, 0x0000)
    await started.wait()

    task = app._node_desc_mfg_codes_task
    await app.disconnect()
    await asyncio.wait([task])

    assert task.cancelled()
    assert app._node_desc_mfg_codes_retry is None


async def test_node_desc_mfg_codes_restore_single_task(node_desc_app):
    """A change right after the old sync stops starts no second sync."""
    app = node_desc_app
    table = app.node_desc_table
    release = asyncio.Event()
    real_wait = asyncio.wait
    syncs = []

    async def blocked_set(nwk: int, manufacturer_code: int) -> None:
        await release.wait()

    async def wait_then_join(tasks, *args, **kwargs):
        result = await real_wait(tasks, *args, **kwargs)
        # A callback running before the restore resumes
        app.handle_join(0x2222, XIAOMI_IEEE, 0x0000)
        syncs.append(app._node_desc_mfg_codes_task)
        return result

    app._ezsp.xncp_set_node_desc_mfg_code.side_effect = blocked_set
    app.handle_join(0x1111, AQARA_IEEE, 0x0000)
    await asyncio.sleep(0)
    old_task = app._node_desc_mfg_codes_task

    app._ezsp.xncp_set_node_desc_mfg_code.side_effect = table.set

    with patch("asyncio.wait", wait_then_join):
        await app._restore_node_desc_mfg_codes()

    # The join only marked the list dirty
    assert syncs == [old_task]
    await _node_desc_synced(app)

    assert table.entries == {0x1111: 0x115F, 0x2222: 0x115F}
    assert app._node_desc_mfg_codes == table.entries


async def test_node_desc_mfg_codes_no_feature(node_desc_app):
    """Without the firmware feature, nothing is sent."""
    app = node_desc_app
    app._ezsp._xncp_features = FirmwareFeatures.NONE

    app.handle_join(0x1111, AQARA_IEEE, 0x0000)
    await _node_desc_synced(app)

    assert app._ezsp.xncp_set_node_desc_mfg_code.mock_calls == []
    assert app._node_desc_mfg_codes_task is None


async def test_node_desc_mfg_codes_disconnected(node_desc_app):
    """A sync queued before a disconnect stops."""
    app = node_desc_app
    ezsp = app._ezsp

    app.handle_join(0x1111, AQARA_IEEE, 0x0000)
    app._ezsp = None
    await _node_desc_synced(app)

    assert ezsp.xncp_set_node_desc_mfg_code.mock_calls == []

    # Also when an entry would be cleared
    app._ezsp = ezsp
    app.handle_join(0x1111, AQARA_IEEE, 0x0000)
    await _node_desc_synced(app)
    app.handle_leave(0x1111, AQARA_IEEE)
    app._ezsp = None
    await _node_desc_synced(app)

    assert ezsp.xncp_clear_node_desc_mfg_code.mock_calls == []

    # And when the whole list would be cleared
    app._ezsp = ezsp
    await app._restore_node_desc_mfg_codes()
    app._ezsp = None
    await _node_desc_synced(app)

    assert ezsp.xncp_clear_all_node_desc_mfg_codes.mock_calls == []


async def test_node_desc_mfg_codes_restart(node_desc_app):
    """Restarting the network sends the whole list again."""
    app = node_desc_app
    table = app.node_desc_table

    app.handle_join(0x1111, AQARA_IEEE, 0x0000)
    await _node_desc_synced(app)
    table.entries.clear()  # The NCP was reset

    app.add_device(XIAOMI_IEEE, 0x2222)
    await app._restore_node_desc_mfg_codes()
    await _node_desc_synced(app)

    assert table.entries == {0x1111: 0x115F, 0x2222: 0x115F}


async def test_node_desc_mfg_codes_restart_while_full(node_desc_app):
    """A join while a full-list sync is being stopped doesn't leave it stuck full."""
    app = node_desc_app
    table = app.node_desc_table
    table.size = 1
    started = asyncio.Event()

    app.handle_join(0x1111, AQARA_IEEE, 0x0000)
    await _node_desc_synced(app)

    async def slow_full_set(nwk: int, manufacturer_code: int) -> None:
        started.set()
        await asyncio.sleep(0)
        await table.set(nwk, manufacturer_code)

    app._ezsp.xncp_set_node_desc_mfg_code.side_effect = slow_full_set
    app.handle_join(0x2222, XIAOMI_IEEE, 0x0000)
    app.get_device(XIAOMI_IEEE).last_seen = 1  # The listed device stays first
    await started.wait()

    restore = asyncio.create_task(app._restore_node_desc_mfg_codes())
    await asyncio.sleep(0)
    app.handle_join(0x3333, OTHER_IEEE, 0x0000)
    await restore
    await _node_desc_synced(app)

    assert table.entries == {0x1111: 0x115F}
    assert app._node_desc_mfg_codes == table.entries

    # Not stuck: the next device is listed once an entry is cleared
    app.handle_leave(0x1111, AQARA_IEEE)
    await _node_desc_synced(app)
    assert table.entries == {0x2222: 0x115F}
