"""Custom EZSP commands."""
from __future__ import annotations

from collections.abc import Callable
import dataclasses
import logging

import zigpy.types as t

from bellows.types import EmberApsFrame, EzspMfgTokenId, RouteRecordStatus, sl_Status

_LOGGER = logging.getLogger(__name__)

MAX_XNCP_FRAME_LENGTH = 119
MAX_XNCP_PAYLOAD_LENGTH = MAX_XNCP_FRAME_LENGTH - 3  # u16 + u8

COMMANDS: dict[XncpCommandId, type[XncpCommandPayload]] = {}
REV_COMMANDS: dict[type[XncpCommandPayload], XncpCommandId] = {}


def register_command(command_id: XncpCommandId) -> Callable[[type], type]:
    def decorator(cls: type) -> type:
        COMMANDS[command_id] = cls
        REV_COMMANDS[cls] = command_id
        return cls

    return decorator


class Bytes(bytes):
    def serialize(self) -> Bytes:
        return self

    @classmethod
    def deserialize(cls, data: bytes) -> tuple[Bytes, bytes]:
        return cls(data), b""


class XncpCommandId(t.enum16):
    GET_SUPPORTED_FEATURES_REQ = 0x0000
    SET_SOURCE_ROUTE_REQ = 0x0001
    GET_MFG_TOKEN_OVERRIDE_REQ = 0x0002
    GET_BUILD_STRING_REQ = 0x0003
    GET_FLOW_CONTROL_TYPE_REQ = 0x0004
    GET_CHIP_INFO_REQ = 0x0005
    SET_ROUTE_TABLE_ENTRY_REQ = 0x0006
    GET_ROUTE_TABLE_ENTRY_REQ = 0x0007
    GET_TX_POWER_INFO_REQ = 0x0008
    SEND_UNICAST_REQ = 0x0009
    SET_NODE_DESC_MFG_CODE_REQ = 0x000A
    CLEAR_NODE_DESC_MFG_CODE_REQ = 0x000B
    SET_LED_STATE_REQ = 0x0F00

    GET_SUPPORTED_FEATURES_RSP = GET_SUPPORTED_FEATURES_REQ | 0x8000
    SET_SOURCE_ROUTE_RSP = SET_SOURCE_ROUTE_REQ | 0x8000
    GET_MFG_TOKEN_OVERRIDE_RSP = GET_MFG_TOKEN_OVERRIDE_REQ | 0x8000
    GET_BUILD_STRING_RSP = GET_BUILD_STRING_REQ | 0x8000
    GET_FLOW_CONTROL_TYPE_RSP = GET_FLOW_CONTROL_TYPE_REQ | 0x8000
    GET_CHIP_INFO_RSP = GET_CHIP_INFO_REQ | 0x8000
    SET_ROUTE_TABLE_ENTRY_RSP = SET_ROUTE_TABLE_ENTRY_REQ | 0x8000
    GET_ROUTE_TABLE_ENTRY_RSP = GET_ROUTE_TABLE_ENTRY_REQ | 0x8000
    GET_TX_POWER_INFO_RSP = GET_TX_POWER_INFO_REQ | 0x8000
    SEND_UNICAST_RSP = SEND_UNICAST_REQ | 0x8000
    SET_NODE_DESC_MFG_CODE_RSP = SET_NODE_DESC_MFG_CODE_REQ | 0x8000
    CLEAR_NODE_DESC_MFG_CODE_RSP = CLEAR_NODE_DESC_MFG_CODE_REQ | 0x8000
    SET_LED_STATE_RSP = SET_LED_STATE_REQ | 0x8000

    UNKNOWN = 0xFFFF


class XncpStatus(t.enum8):
    """Status byte of an XNCP frame.

    The firmware types this byte as the SDK's native status type: an `EmberStatus` in
    Gecko SDK 4.x builds, the low octet of an `sl_status_t` in Simplicity SDK builds.
    The values current firmware emits happen not to overlap, so both encodings fit
    into one enum, but only `OK` (zero under either) is relied upon: every other value
    is treated as an opaque failure.
    """

    OK = 0x00

    # Gecko SDK 4.x: `EmberStatus`
    EMBER_BAD_ARGUMENT = 0x02
    EMBER_NOT_FOUND = 0x03
    EMBER_TABLE_FULL = 0xB4

    # Simplicity SDK: low octet of an `sl_status_t`
    SL_STATUS_FULL = 0x1C
    SL_STATUS_INVALID_PARAMETER = 0x21
    SL_STATUS_NOT_FOUND = 0x2D


@dataclasses.dataclass
class XncpCommand:
    command_id: XncpCommandId
    status: XncpStatus
    payload: XncpCommandPayload

    @classmethod
    def from_payload(cls, payload: XncpCommandPayload) -> XncpCommand:
        return cls(
            command_id=REV_COMMANDS[type(payload)],
            status=XncpStatus.OK,
            payload=payload,
        )

    @classmethod
    def from_bytes(cls, data: bytes) -> XncpCommand:
        command_id, data = XncpCommandId.deserialize(data)
        status, data = XncpStatus.deserialize(data)

        if command_id not in COMMANDS:
            raise ValueError(
                f"Unknown XNCP command ID: 0x{command_id:04X} (payload {data!r})"
            )

        payload, rest = COMMANDS[command_id].deserialize(data)

        if rest:
            _LOGGER.debug("Unparsed data remains after %s frame: %s", payload, rest)

        return cls(command_id=command_id, status=status, payload=payload)

    def serialize(self) -> Bytes:
        return (
            self.command_id.serialize()
            + self.status.serialize()
            + self.payload.serialize()
        )


class FirmwareFeatures(t.bitmap32):
    NONE = 0

    # The firmware passes through all group traffic, regardless of group membership
    MEMBER_OF_ALL_GROUPS = 1 << 0

    # Source routes can be overridden by the application
    MANUAL_SOURCE_ROUTE = 1 << 1

    # The firmware supports overriding some manufacturing tokens
    MFG_TOKEN_OVERRIDES = 1 << 2

    # The firmware contains a free-form build string
    BUILD_STRING = 1 << 3

    # The flow control type (software or hardware) can be queried
    FLOW_CONTROL_TYPE = 1 << 4

    # Chip info (e.g. name, RAM size) can be read
    CHIP_INFO = 1 << 5

    # Route table entries can be set
    RESTORE_ROUTE_TABLE = 1 << 6

    # Recommended and maximum TX power can be queried by country code
    TX_POWER_INFO = 1 << 7

    # A unicast can be sent, its source route and extended timeout applied, in a
    # single command
    COMBINED_SEND = 1 << 8

    # The manufacturer code in the node descriptor can be set per requesting device
    NODE_DESC_MFG_CODE = 1 << 9

    # The firmware exposes adapter LED control
    LED_CONTROL = 1 << 31


class XncpCommandPayload(t.Struct):
    pass


class FlowControlType(t.enum8):
    SOFTWARE = 0x00
    HARDWARE = 0x01


@register_command(XncpCommandId.GET_SUPPORTED_FEATURES_REQ)
class GetSupportedFeaturesReq(XncpCommandPayload):
    pass


@register_command(XncpCommandId.GET_SUPPORTED_FEATURES_RSP)
class GetSupportedFeaturesRsp(XncpCommandPayload):
    features: FirmwareFeatures


@register_command(XncpCommandId.SET_SOURCE_ROUTE_REQ)
class SetSourceRouteReq(XncpCommandPayload):
    destination: t.NWK
    source_route: t.List[t.NWK]


@register_command(XncpCommandId.SET_SOURCE_ROUTE_RSP)
class SetSourceRouteRsp(XncpCommandPayload):
    pass


@register_command(XncpCommandId.GET_MFG_TOKEN_OVERRIDE_REQ)
class GetMfgTokenOverrideReq(XncpCommandPayload):
    token: EzspMfgTokenId


@register_command(XncpCommandId.GET_MFG_TOKEN_OVERRIDE_RSP)
class GetMfgTokenOverrideRsp(XncpCommandPayload):
    value: Bytes


@register_command(XncpCommandId.GET_BUILD_STRING_REQ)
class GetBuildStringReq(XncpCommandPayload):
    pass


@register_command(XncpCommandId.GET_BUILD_STRING_RSP)
class GetBuildStringRsp(XncpCommandPayload):
    build_string: Bytes


@register_command(XncpCommandId.GET_FLOW_CONTROL_TYPE_REQ)
class GetFlowControlTypeReq(XncpCommandPayload):
    pass


@register_command(XncpCommandId.GET_FLOW_CONTROL_TYPE_RSP)
class GetFlowControlTypeRsp(XncpCommandPayload):
    flow_control_type: FlowControlType


@register_command(XncpCommandId.GET_CHIP_INFO_REQ)
class GetChipInfoReq(XncpCommandPayload):
    pass


@register_command(XncpCommandId.GET_CHIP_INFO_RSP)
class GetChipInfoRsp(XncpCommandPayload):
    ram_size: t.uint32_t
    part_number: t.CharacterString


@register_command(XncpCommandId.SET_ROUTE_TABLE_ENTRY_REQ)
class SetRouteTableEntryReq(XncpCommandPayload):
    index: t.uint8_t
    destination: t.NWK
    next_hop: t.NWK
    status: RouteRecordStatus
    cost: t.uint8_t


@register_command(XncpCommandId.SET_ROUTE_TABLE_ENTRY_RSP)
class SetRouteTableEntryRsp(XncpCommandPayload):
    pass


@register_command(XncpCommandId.GET_ROUTE_TABLE_ENTRY_REQ)
class GetRouteTableEntryReq(XncpCommandPayload):
    index: t.uint8_t


@register_command(XncpCommandId.GET_ROUTE_TABLE_ENTRY_RSP)
class GetRouteTableEntryRsp(XncpCommandPayload):
    destination: t.NWK
    next_hop: t.NWK
    status: RouteRecordStatus
    cost: t.uint8_t


@register_command(XncpCommandId.GET_TX_POWER_INFO_REQ)
class GetTxPowerInfoReq(XncpCommandPayload):
    country_code: Bytes


@register_command(XncpCommandId.GET_TX_POWER_INFO_RSP)
class GetTxPowerInfoRsp(XncpCommandPayload):
    recommended_power_dbm: t.int8s
    max_power_dbm: t.int8s


class SendUnicastFlags(t.bitmap8):
    NONE = 0

    # The extended timeout for the destination should be set before sending
    EXTENDED_TIMEOUT = 1 << 0

    # A manual source route should be installed before sending
    SOURCE_ROUTE = 1 << 1


@register_command(XncpCommandId.SEND_UNICAST_REQ)
class SendUnicastReq(XncpCommandPayload):
    flags: SendUnicastFlags
    destination: t.NWK
    aps_frame: EmberApsFrame
    message_tag: t.uint8_t

    ieee: t.EUI64 = t.StructField(
        requires=lambda s: SendUnicastFlags.EXTENDED_TIMEOUT in s.flags
    )
    extended_timeout: t.Bool = t.StructField(
        requires=lambda s: SendUnicastFlags.EXTENDED_TIMEOUT in s.flags
    )

    source_route: t.LVList[t.NWK, t.uint8_t] = t.StructField(
        requires=lambda s: SendUnicastFlags.SOURCE_ROUTE in s.flags
    )

    data: Bytes


@register_command(XncpCommandId.SEND_UNICAST_RSP)
class SendUnicastRsp(XncpCommandPayload):
    status: sl_Status
    sequence: t.uint8_t


@register_command(XncpCommandId.SET_NODE_DESC_MFG_CODE_REQ)
class SetNodeDescMfgCodeReq(XncpCommandPayload):
    nwk: t.NWK
    manufacturer_code: t.uint16_t


@register_command(XncpCommandId.SET_NODE_DESC_MFG_CODE_RSP)
class SetNodeDescMfgCodeRsp(XncpCommandPayload):
    pass


@register_command(XncpCommandId.CLEAR_NODE_DESC_MFG_CODE_REQ)
class ClearNodeDescMfgCodeReq(XncpCommandPayload):
    # `0xFFFF` clears every entry
    nwk: t.NWK


@register_command(XncpCommandId.CLEAR_NODE_DESC_MFG_CODE_RSP)
class ClearNodeDescMfgCodeRsp(XncpCommandPayload):
    pass


@register_command(XncpCommandId.SET_LED_STATE_REQ)
class SetLedStateReq(XncpCommandPayload):
    red: t.uint8_t
    green: t.uint8_t
    blue: t.uint8_t


@register_command(XncpCommandId.SET_LED_STATE_RSP)
class SetLedStateRsp(XncpCommandPayload):
    pass


@register_command(XncpCommandId.UNKNOWN)
class Unknown(XncpCommandPayload):
    pass
