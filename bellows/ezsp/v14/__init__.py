""""EZSP Protocol version 14 protocol handler."""
from __future__ import annotations

from collections.abc import AsyncGenerator

import bellows.types as t

from . import commands
from ..v13 import EZSPv13

NULL_NODE_ID = 0xFFFF


class EZSPv14(EZSPv13):
    """EZSP Version 14 Protocol version handler."""

    VERSION = 14
    COMMANDS = commands.COMMANDS

    async def read_address_table(self) -> AsyncGenerator[tuple[t.NWK, t.EUI64]]:
        (status, addr_table_size) = await self.getConfigurationValue(
            configId=t.EzspConfigId.CONFIG_ADDRESS_TABLE_SIZE
        )

        for idx in range(addr_table_size + 100):
            (status, nwk, eui64) = await self.getAddressTableInfo(index=idx)

            if status != t.sl_Status.OK:
                continue

            if eui64 in (
                t.EUI64.convert("00:00:00:00:00:00:00:00"),
                t.EUI64.convert("FF:FF:FF:FF:FF:FF:FF:FF"),
            ):
                continue

            yield nwk, eui64

    async def _export_key(self, key_type: t.SecurityManagerKeyType) -> t.KeyData:
        status, key, _ = await self.exportKey(context=self._key_context(key_type))
        assert status == t.sl_Status.OK

        return key

    async def leave_network(
        self,
        options: t.SlZigbeeLeaveNetworkOption = (
            t.SlZigbeeLeaveNetworkOption.WITH_NO_OPTION
        ),
    ) -> t.sl_Status:
        (status,) = await self.leaveNetwork(options=options)
        return status

    async def send_unicast(
        self,
        nwk: t.NWK,
        aps_frame: t.EmberApsFrame,
        message_tag: t.uint8_t,
        data: bytes,
    ) -> tuple[t.sl_Status, t.uint8_t]:
        status, sequence = await self.sendUnicast(
            message_type=t.EmberOutgoingMessageType.OUTGOING_DIRECT,
            nwk=nwk,
            aps_frame=aps_frame,
            message_tag=message_tag,
            message=data,
        )

        return status, sequence

    async def send_multicast(
        self,
        aps_frame: t.EmberApsFrame,
        radius: t.uint8_t,
        non_member_radius: t.uint8_t,
        message_tag: t.uint8_t,
        data: bytes,
        alias: t.NWK | None = None,
        alias_seq: t.uint8_t | None = None,
    ) -> tuple[t.sl_Status, t.uint8_t]:
        status, sequence = await self.sendMulticast(
            aps_frame=aps_frame,
            hops=radius,
            broadcast_addr=t.BroadcastAddress.RX_ON_WHEN_IDLE,
            alias=NULL_NODE_ID if alias is None else alias,
            # NWK sequence, only used with an alias
            sequence=0x00 if alias_seq is None else alias_seq,
            message_tag=message_tag,
            message=data,
        )

        return status, sequence

    async def send_broadcast(
        self,
        address: t.BroadcastAddress,
        aps_frame: t.EmberApsFrame,
        radius: t.uint8_t,
        message_tag: t.uint8_t,
        aps_sequence: t.uint8_t,
        data: bytes,
        alias: t.NWK | None = None,
        alias_seq: t.uint8_t | None = None,
    ) -> tuple[t.sl_Status, t.uint8_t]:
        # `aps_sequence` is not used

        status, sequence = await self.sendBroadcast(
            alias=NULL_NODE_ID if alias is None else alias,
            destination=address,
            # NWK sequence, only used with an alias
            sequence=0x00 if alias_seq is None else alias_seq,
            aps_frame=aps_frame,
            radius=radius,
            message_tag=message_tag,
            message=data,
        )

        return status, sequence

    async def _get_extended_timeout(self, ieee: t.EUI64) -> bool:
        (status,) = await self.getExtendedTimeout(remoteEui64=ieee)

        # `FAIL` means that the normal retry interval is used
        return status == t.sl_Status.OK

    async def _lookup_node_id_by_eui64(self, ieee: t.EUI64) -> t.NWK | None:
        (status, node_id) = await self.lookupNodeIdByEui64(eui64=ieee)

        if status != t.sl_Status.OK or node_id == 0xFFFF:
            return None

        return node_id
