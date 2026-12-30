from zigpy.types import EUI64, NWK

import bellows.types as t

from ..v19.commands import COMMANDS as COMMANDS_v19

# Simplicity SDK 2026.12.0 adds the receive `channel` to the end of the
# `sl_zigbee_rx_packet_info_t` structure, so every callback carrying it changes on the
# wire. Frame IDs are unchanged.
COMMANDS = {
    **COMMANDS_v19,
    "incomingMessageHandler": (
        0x0045,
        {},
        {
            "message_type": t.EmberIncomingMessageType,
            "aps_frame": t.EmberApsFrame,
            "nwk": NWK,
            "eui64": EUI64,
            "binding_index": t.uint8_t,
            "address_index": t.uint8_t,
            "lqi": t.uint8_t,
            "rssi": t.int8s,
            "timestamp": t.uint32_t,
            "channel": t.uint8_t,  # Added in EZSPv20
            "message": t.LVBytes,
        },
    ),
    "macPassthroughMessageHandler": (
        0x0097,
        {},
        {
            "messageType": t.EmberMacPassthroughType,
            "packetInfo": t.SlRxPacketInfoV20,
            "messageContents": t.LVBytes,
        },
    ),
    "macFilterMatchMessageHandler": (
        0x0046,
        {},
        {
            "filterValueMatch": t.uint16_t,
            "legacyPassthroughType": t.EmberMacPassthroughType,
            "packetInfo": t.SlRxPacketInfoV20,
            "messageContents": t.LVBytes,
        },
    ),
    "incomingBootloadMessageHandler": (
        0x0092,
        {},
        {
            "longId": t.EUI64,
            "packetInfo": t.SlRxPacketInfoV20,
            "messageContents": t.LVBytes,
        },
    ),
    "zllNetworkFoundHandler": (
        0x00B6,
        {},
        {
            "networkInfo": t.EmberZllNetwork,
            "isDeviceInfoNull": t.Bool,
            "deviceInfo": t.EmberZllDeviceInfoRecord,
            "packetInfo": t.SlRxPacketInfoV20,
        },
    ),
    "zllAddressAssignmentHandler": (
        0x00B8,
        {},
        {
            "addressInfo": t.EmberZllAddressAssignment,
            "packetInfo": t.SlRxPacketInfoV20,
        },
    ),
}
