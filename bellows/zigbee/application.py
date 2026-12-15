from __future__ import annotations

import asyncio
from asyncio import timeout as asyncio_timeout
from collections.abc import AsyncGenerator
import contextlib
import dataclasses
from datetime import UTC, datetime, timedelta
import importlib.metadata
import logging
import os
import statistics

import zigpy.application
import zigpy.config
import zigpy.device
import zigpy.endpoint
from zigpy.exceptions import (
    CannotWriteNetworkSettings,
    DestructiveWriteNetworkSettings,
    NetworkNotFormed,
)
import zigpy.state
import zigpy.types
import zigpy.util
import zigpy.zdo.types as zdo_t
import zigpy.zgp.types as zgp_t

import bellows
from bellows.config import (
    CONF_BELLOWS_CONFIG,
    CONF_EZSP_CONFIG,
    CONF_EZSP_POLICIES,
    CONF_MANUAL_SOURCE_ROUTING,
    CONF_USE_THREAD,
    CONFIG_SCHEMA,
)
from bellows.exception import (
    ControllerError,
    EzspError,
    InvalidCommandError,
    InvalidTxPower,
    PayloadTooLongError,
    StackAlreadyRunning,
    XncpStatusError,
)
import bellows.ezsp
from bellows.ezsp.xncp import FirmwareFeatures, XncpStatus
import bellows.multicast
import bellows.types as t
from bellows.zigbee import repairs
from bellows.zigbee.device import EZSPEndpoint, EZSPGroupEndpoint
import bellows.zigbee.util as util

MESSAGE_SEND_TIMEOUT_MAINS = 3
MESSAGE_SEND_TIMEOUT_BATTERY = 8

COUNTER_EZSP_BUFFERS = "EZSP_FREE_BUFFERS"
COUNTER_NWK_CONFLICTS = "nwk_conflicts"
COUNTER_RESET_REQ = "reset_requests"
COUNTER_RESET_SUCCESS = "reset_success"
COUNTER_RX_BCAST = "broadcast_rx"
COUNTER_RX_MCAST = "multicast_rx"
COUNTER_RX_UNICAST = "unicast_rx"
COUNTER_UNKNOWN_DEVICE = "unknown_device_rx"
COUNTER_WATCHDOG = "watchdog_reset_requests"
COUNTERS_EZSP = "ezsp_counters"
COUNTERS_CTRL = "controller_app_counters"
DEFAULT_MFG_ID = 0x1049
EZSP_COUNTERS_CLEAR_IN_WATCHDOG_PERIODS = 180
EZSP_DEFAULT_RADIUS = 0
EZSP_MULTICAST_NON_MEMBER_RADIUS = 3
MFG_ID_RESET_DELAY = 180
NODE_DESC_MFG_CODE_RETRY_DELAY = 60
RESET_ATTEMPT_BACKOFF_TIME = 5
NETWORK_UP_TIMEOUT_S = 10
MAX_WATCHDOG_FAILURES = 4
# The NCP and routers open their permit windows after the join window's timer starts,
# keep the join keys a little longer so joins at the end of those windows still work
JOIN_WINDOW_GRACE_S = 2
# The NCP transmits a GPDF about 20ms after taking it from its queue, but drops some
# without reporting them
GPDF_SENT_GRACE_S = 1
IEEE_PREFIX_MFG_ID = {
    "04:CF:8C": 0x115F,  # Xiaomi
    "54:EF:44": 0x115F,  # Lumi
}

DEFAULT_TX_POWER = 8  # dBm

LIB_VERSION = importlib.metadata.version("bellows")
LOGGER = logging.getLogger(__name__)

GP_SECURITY_STATUSES = {
    # The NCP reports a GPDF it authenticated itself as `SUCCESS`, not `MATCH`
    (t.EmberStatus, t.EmberStatus.SUCCESS): zgp_t.SecurityStatus.SecuritySuccess,
    (t.EmberStatus, t.EmberStatus.MATCH): zgp_t.SecurityStatus.SecuritySuccess,
    (t.EmberStatus, t.EmberStatus.PASS_UNPROCESSED): zgp_t.SecurityStatus.Unprocessed,
    (t.EmberStatus, t.EmberStatus.NO_SECURITY): zgp_t.SecurityStatus.NoSecurity,
    (t.EmberStatus, t.EmberStatus.COUNTER_FAILURE): zgp_t.SecurityStatus.CounterFailure,
    (t.EmberStatus, t.EmberStatus.AUTH_FAILURE): zgp_t.SecurityStatus.AuthFailure,
    (t.EmberStatus, t.EmberStatus.UNPROCESSED): zgp_t.SecurityStatus.Unprocessed,
    (t.sl_GpStatus, t.sl_GpStatus.OK): zgp_t.SecurityStatus.SecuritySuccess,
    (t.sl_GpStatus, t.sl_GpStatus.MATCH): zgp_t.SecurityStatus.SecuritySuccess,
    (t.sl_GpStatus, t.sl_GpStatus.UNPROCESSED): zgp_t.SecurityStatus.Unprocessed,
    (t.sl_GpStatus, t.sl_GpStatus.PASS_UNPROCESSED): zgp_t.SecurityStatus.Unprocessed,
    (t.sl_GpStatus, t.sl_GpStatus.NO_SECURITY): zgp_t.SecurityStatus.NoSecurity,
    (t.sl_GpStatus, t.sl_GpStatus.AUTH_FAILURE): zgp_t.SecurityStatus.AuthFailure,
}


@dataclasses.dataclass
class JoinWindow:
    link_keys: dict[t.EUI64, t.KeyData] | None
    close_event: asyncio.Event
    timer: asyncio.TimerHandle
    task: asyncio.Task


class ControllerApplication(zigpy.application.ControllerApplication):
    SCHEMA = CONFIG_SCHEMA

    _watchdog_period = 10
    _probe_configs = [
        {zigpy.config.CONF_DEVICE_BAUDRATE: 115200},
        {zigpy.config.CONF_DEVICE_BAUDRATE: 460800},
        {zigpy.config.CONF_DEVICE_BAUDRATE: 57600},
    ]

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self._ctrl_event = asyncio.Event()
        self._created_device_endpoints: list[zdo_t.SimpleDescriptor] = []
        self._ezsp = None
        self._multicast = None
        self._mfg_id_task: asyncio.Task | None = None

        # The manufacturer codes the firmware answers Node_Desc_req with, per address.
        # `None` if a command's outcome is unknown.
        self._node_desc_mfg_codes: dict[t.NWK, int | None] = {}
        self._node_desc_mfg_codes_owners: dict[t.NWK, t.EUI64] = {}
        self._node_desc_mfg_codes_left: set[t.EUI64] = set()
        self._node_desc_mfg_codes_clear_all = False
        self._node_desc_mfg_codes_full = False
        self._node_desc_mfg_codes_dirty = False
        self._node_desc_mfg_codes_task: asyncio.Task | None = None
        self._node_desc_mfg_codes_retry: asyncio.TimerHandle | None = None
        self._node_desc_mfg_codes_restoring = False
        self._node_desc_mfg_codes_warned = False
        self._join_window: JoinWindow | None = None
        self._join_window_lock = asyncio.Lock()
        self._pending_requests = {}
        self._watchdog_failures = 0
        self._watchdog_feed_counter = 0

        self._req_lock = asyncio.Lock()
        self._packet_capture_channel: int | None = None

        # The NCP queues a single GPDF for all GPDs
        self._gpdf_lock = asyncio.Lock()
        self._gpdf_sent: asyncio.Future[None] | None = None

    @property
    def controller_event(self):
        """Return asyncio.Event for controller app."""
        return self._ctrl_event

    @property
    def is_controller_running(self):
        """Return True if controller was successfully initialized."""
        return self.controller_event.is_set() and self._ezsp.is_ezsp_running

    @property
    def multicast(self):
        """Return EZSP MulticastController."""
        return self._multicast

    async def add_endpoint(self, descriptor: zdo_t.SimpleDescriptor) -> None:
        """Add endpoint."""
        (status,) = await self._ezsp.addEndpoint(
            endpoint=descriptor.endpoint,
            profileId=descriptor.profile,
            deviceId=descriptor.device_type,
            deviceVersion=descriptor.device_version,
            inputClusterCount=len(descriptor.input_clusters),
            outputClusterCount=len(descriptor.output_clusters),
            inputClusterList=descriptor.input_clusters,
            outputClusterList=descriptor.output_clusters,
        )

        if t.sl_Status.from_ember_status(status) != t.sl_Status.OK:
            raise StackAlreadyRunning()

        self._created_device_endpoints.append(descriptor)

    async def cleanup_tc_link_key(self, ieee: t.EUI64) -> None:
        """Remove tc link_key for the given device."""
        (index,) = await self._ezsp.findKeyTableEntry(address=ieee, linkKey=True)
        if index != 0xFF:
            # found a key
            status = await self._ezsp.eraseKeyTableEntry(index=index)
            LOGGER.debug("Cleaned up TC link key for %s device: %s", ieee, status)

    async def _get_board_info(self) -> tuple[str, str, str] | tuple[None, None, None]:
        """Get the board info, handling errors when `getMfgToken` is not supported."""
        try:
            return await self._ezsp.get_board_info()
        except EzspError as exc:
            LOGGER.info("EZSP Radio does not support getMfgToken command: %r", exc)

        return None, None, None

    async def _get_recommended_tx_power(self, country: str) -> float:
        """Get firmware recommended TX power for the given country."""
        if FirmwareFeatures.TX_POWER_INFO not in self._ezsp._xncp_features:
            return await super()._get_recommended_tx_power(country)

        tx_power_info = await self._ezsp.xncp_get_tx_power_info(country)
        return tx_power_info.recommended_power_dbm

    async def _get_maximum_tx_power(self, country: str) -> float:
        """Get firmware maximum TX power for the given country."""
        if FirmwareFeatures.TX_POWER_INFO not in self._ezsp._xncp_features:
            return await super()._get_maximum_tx_power(country)

        tx_power_info = await self._ezsp.xncp_get_tx_power_info(country)
        return tx_power_info.max_power_dbm

    async def _set_tx_power(self, tx_power: float) -> float | None:
        """Set TX power (if supported by the radio), returning the actual TX power."""
        actual_power = int(tx_power)
        await self._ezsp.setRadioPower(power=actual_power)

        # We intentionally do not reset after changing the TX power. Instead, we just
        # persist the changes to NVRAM (if necessary), they will be reloaded on next
        # boot.
        await repairs.update_tx_power(self._ezsp, tx_power=actual_power)

        return float(actual_power)

    async def connect(self) -> None:
        self._ezsp = bellows.ezsp.EZSP(self.config[zigpy.config.CONF_DEVICE], self)

        try:
            await self._ezsp.connect(use_thread=self.config[CONF_USE_THREAD])

            # Writing config is required here because network info can't be loaded
            await self._ezsp.write_config(self.config[CONF_EZSP_CONFIG])

            self._created_device_endpoints.clear()
            await self.register_endpoints()
        except Exception:
            if self._ezsp is not None:
                await self._ezsp.disconnect()
                self._ezsp = None
            raise

    async def _ensure_network_running(self) -> bool:
        """Ensures the network is currently running and returns whether or not the network
        was started.
        """
        (state,) = await self._ezsp.networkState()

        if state == t.EmberNetworkStatus.JOINED_NETWORK:
            return False

        with self._ezsp.wait_for_stack_status(t.sl_Status.NETWORK_UP) as stack_status:
            init_status = await self._ezsp.initialize_network()

            if init_status == t.sl_Status.NOT_JOINED:
                raise NetworkNotFormed("Node is not part of a network")
            elif init_status != t.sl_Status.OK:
                raise ControllerError(f"Failed to initialize network: {init_status!r}")

            async with asyncio_timeout(NETWORK_UP_TIMEOUT_S):
                await stack_status

        return True

    async def start_network(self):
        ezsp = self._ezsp

        await self._ensure_network_running()

        if await repairs.fix_invalid_tclk_partner_ieee(ezsp):
            await self._reset()
            await self._ensure_network_running()

        if self.config[zigpy.config.CONF_SOURCE_ROUTING]:
            await ezsp.set_source_routing(enabled=True)
        else:
            await ezsp.set_source_routing(enabled=False)

        await ezsp._protocol.update_policies(self.config[CONF_EZSP_POLICIES])
        await self.load_network_info(load_devices=False)

        for cnt_group in self.state.counters:
            cnt_group.reset()

        ezsp.add_callback(self.ezsp_callback_handler)
        self.controller_event.set()

        group_membership = {}

        if FirmwareFeatures.MEMBER_OF_ALL_GROUPS in self._ezsp._xncp_features:
            # If the firmware passes through all incoming group messages, do nothing
            endpoint_cls = EZSPEndpoint
        else:
            endpoint_cls = EZSPGroupEndpoint

            try:
                db_device = self.get_device(ieee=self.state.node_info.ieee)
            except KeyError:
                pass
            else:
                if 1 in db_device.endpoints:
                    group_membership = db_device.endpoints[1].member_of

        ezsp_device = zigpy.device.Device(
            application=self,
            ieee=self.state.node_info.ieee,
            nwk=self.state.node_info.nwk,
        )
        self.devices[self.state.node_info.ieee] = ezsp_device

        # The coordinator device does not respond to attribute reads so we have to
        # divine the internal NCP state.
        for zdo_desc in self._created_device_endpoints:
            ep = endpoint_cls.from_descriptor(ezsp_device, zdo_desc.endpoint, zdo_desc)
            ezsp_device.endpoints[zdo_desc.endpoint] = ep
            ezsp_device.model = ep.model
            ezsp_device.manufacturer = ep.manufacturer

        await ezsp_device.schedule_initialize()

        if FirmwareFeatures.MEMBER_OF_ALL_GROUPS not in self._ezsp._xncp_features:
            ezsp_device.endpoints[1].member_of.update(group_membership)
            self._multicast = bellows.multicast.Multicast(ezsp)
            await self._multicast.startup(ezsp_device)

        if self._config[zigpy.config.CONF_MAX_CONCURRENT_REQUESTS] in (
            None,
            zigpy.config.defaults.CONF_MAX_CONCURRENT_REQUESTS_DEFAULT,
        ):
            max_concurrent_requests = await self._ezsp.get_default_adapter_concurrency()
        else:
            max_concurrent_requests = self._config[
                zigpy.config.CONF_MAX_CONCURRENT_REQUESTS
            ]

        LOGGER.debug("Setting adapter concurrency to %d", max_concurrent_requests)
        self._concurrent_requests_semaphore.max_concurrency = max_concurrent_requests

        backup = self.backups.most_recent_backup()
        if backup is not None:
            await self._restore_route_table(backup.network_info.route_table)

        await self._restore_node_desc_mfg_codes()

    async def _restore_route_table(self, route_table: dict[t.NWK, t.NWK]) -> None:
        if FirmwareFeatures.RESTORE_ROUTE_TABLE not in self._ezsp._xncp_features:
            LOGGER.debug(
                "Firmware does not support writing route table, cannot restore"
            )
            return

        LOGGER.debug("Restoring route table: %s", route_table)

        for index, (dest, next_hop) in enumerate(route_table.items()):
            # We unconditionally restore route table entries
            await self._ezsp.xncp_set_route_table_entry(
                index=index,
                destination=dest,
                next_hop=next_hop,
                status=t.RouteRecordStatus.ACTIVE_AGE_2,
                cost=0,  # unused
            )

    async def load_network_info(self, *, load_devices=False) -> None:
        ezsp = self._ezsp

        await self._ensure_network_running()

        status, node_type, nwk_params = await ezsp.getNetworkParameters()
        assert t.sl_Status.from_ember_status(status) == t.sl_Status.OK

        if node_type != t.EmberNodeType.COORDINATOR:
            raise NetworkNotFormed("Device not configured as coordinator")

        (nwk,) = await ezsp.getNodeId()
        (ieee,) = await ezsp.getEui64()

        brd_manuf, brd_name, version = await self._get_board_info()

        self.state.node_info = zigpy.state.NodeInfo(
            nwk=zigpy.types.NWK(nwk),
            ieee=zigpy.types.EUI64(ieee),
            logical_type=node_type.zdo_logical_type,
            manufacturer=brd_manuf,
            model=brd_name,
            version=version,
        )

        (status, security_level) = await ezsp.getConfigurationValue(
            configId=t.EzspConfigId.CONFIG_SECURITY_LEVEL
        )
        assert t.sl_Status.from_ember_status(status) == t.sl_Status.OK
        security_level = zigpy.types.uint8_t(security_level)

        network_key = await ezsp.get_network_key()
        tc_link_key = await ezsp.get_tc_link_key()

        (status, state) = await ezsp.getCurrentSecurityState()
        assert t.sl_Status.from_ember_status(status) == t.sl_Status.OK

        stack_specific = {}

        if (
            t.EmberCurrentSecurityBitmask.TRUST_CENTER_USES_HASHED_LINK_KEY
            in state.bitmask
        ):
            stack_specific["ezsp"] = {"hashed_tclk": tc_link_key.key.serialize().hex()}
            tc_link_key.key = zigpy.types.KeyData(b"ZigBeeAlliance09")

        # The TCLK IEEE address is returned as `FF:FF:FF:FF:FF:FF:FF:FF`
        if self.state.node_info.logical_type == zdo_t.LogicalType.Coordinator:
            tc_link_key.partner_ieee = self.state.node_info.ieee

        can_burn_userdata_custom_eui64 = await ezsp.can_burn_userdata_custom_eui64()
        can_rewrite_custom_eui64 = await ezsp.can_rewrite_custom_eui64()

        if FirmwareFeatures.FLOW_CONTROL_TYPE in ezsp._xncp_features:
            flow_control = await ezsp.xncp_get_flow_control_type()
        else:
            flow_control = None

        if FirmwareFeatures.CHIP_INFO in ezsp._xncp_features:
            chip_info = await ezsp.xncp_get_chip_info()
        else:
            chip_info = None

        self.state.network_info = zigpy.state.NetworkInfo(
            source=f"bellows@{LIB_VERSION}",
            extended_pan_id=zigpy.types.ExtendedPanId(nwk_params.extendedPanId),
            pan_id=zigpy.types.PanId(nwk_params.panId),
            nwk_update_id=zigpy.types.uint8_t(nwk_params.nwkUpdateId),
            nwk_manager_id=zigpy.types.NWK(nwk_params.nwkManagerId),
            channel=zigpy.types.uint8_t(nwk_params.radioChannel),
            channel_mask=zigpy.types.Channels(nwk_params.channels),
            security_level=zigpy.types.uint8_t(security_level),
            network_key=network_key,
            tc_link_key=tc_link_key,
            key_table=[],
            children=[],
            nwk_addresses={},
            tx_power=nwk_params.radioTxPower,
            stack_specific=stack_specific,
            metadata={
                "ezsp": {
                    "chip_info": (
                        chip_info.as_dict(recursive=True)
                        if chip_info is not None
                        else None
                    ),
                    "stack_version": ezsp.ezsp_version,
                    "can_burn_userdata_custom_eui64": can_burn_userdata_custom_eui64,
                    "can_rewrite_custom_eui64": can_rewrite_custom_eui64,
                    "flow_control": (
                        flow_control.name.lower() if flow_control is not None else None
                    ),
                },
                # Z2M will not load EZSP backups without this internal key
                "ezspVersion": ezsp.ezsp_version,
            },
        )

        if not load_devices:
            return

        async for link_key in ezsp.read_link_keys():
            self.state.network_info.key_table.append(link_key)

        async for nwk, eui64, _node_type in ezsp.read_child_data():
            self.state.network_info.children.append(eui64)
            self.state.network_info.nwk_addresses[eui64] = nwk

        async for nwk, eui64 in ezsp.read_address_table():
            self.state.network_info.nwk_addresses[eui64] = nwk

        if FirmwareFeatures.RESTORE_ROUTE_TABLE in ezsp._xncp_features:
            (status, route_table_size) = await ezsp.getConfigurationValue(
                t.EzspConfigId.CONFIG_ROUTE_TABLE_SIZE
            )

            for index in range(route_table_size):
                try:
                    rsp = await ezsp.xncp_get_route_table_entry(index=index)
                except InvalidCommandError:
                    break

                if (
                    rsp.status
                    not in (
                        t.RouteRecordStatus.ACTIVE_AGE_0,
                        t.RouteRecordStatus.ACTIVE_AGE_1,
                        t.RouteRecordStatus.ACTIVE_AGE_2,
                    )
                    or rsp.destination == 0xFFFF
                    or rsp.next_hop == 0xFFFF
                ):
                    continue

                self.state.network_info.route_table[rsp.destination] = rsp.next_hop

    async def can_write_network_settings(
        self,
        *,
        network_info: zigpy.state.NetworkInfo,
        node_info: zigpy.state.NodeInfo,
    ) -> bool:
        # If we are not overwriting the EUI64, we can always write the network info
        if node_info.ieee == zigpy.types.EUI64.UNKNOWN:
            return True

        ezsp = self._ezsp
        stack_specific = network_info.stack_specific.get("ezsp", {})
        (current_eui64,) = await ezsp.getEui64()

        # If we are not actually replacing the EUI64, we can write the network info
        if node_info.ieee == current_eui64:
            return True

        # If the adapter supports EUI64 rewriting, we can always write the network info
        if await ezsp.can_rewrite_custom_eui64():
            return True

        # If the adapter does not support EUI64 rewriting, we cannot proceed
        if not await ezsp.can_burn_userdata_custom_eui64():
            _, _, version = await self._get_board_info()
            raise CannotWriteNetworkSettings(
                f"Please upgrade your adapter firmware. The adapter IEEE address"
                f" has been overwritten and firmware {version!r} does not support"
                f" writing it a second time."
            )

        # Otherwise, we need explicit confirmation
        if not stack_specific.get(
            "i_understand_i_can_update_eui64_only_once_and_i_still_want_to_do_it"
        ):
            _, _, version = await self._get_board_info()
            raise DestructiveWriteNetworkSettings(
                f"Please upgrade your adapter firmware. The adapter IEEE address"
                f" needs to be replaced and firmware {version!r} does not support"
                f" writing it multiple times."
            )

        return True

    async def write_network_info(
        self, *, network_info: zigpy.state.NetworkInfo, node_info: zigpy.state.NodeInfo
    ) -> None:
        ezsp = self._ezsp

        # Throw an error early if we can't actually restore
        await self.can_write_network_settings(
            network_info=network_info, node_info=node_info
        )
        await self.reset_network_info()

        stack_specific = network_info.stack_specific.get("ezsp", {})
        (current_eui64,) = await ezsp.getEui64()

        if (
            node_info.ieee != zigpy.types.EUI64.UNKNOWN
            and node_info.ieee != current_eui64
        ):
            if await ezsp.can_rewrite_custom_eui64():
                await ezsp.write_custom_eui64(node_info.ieee)
            else:
                assert await ezsp.can_burn_userdata_custom_eui64()
                await ezsp.write_custom_eui64(node_info.ieee, burn_into_userdata=True)

            await self._reset()
        else:
            # If we do not write the new EUI64, don't mess up key entries with the
            # unwritten EUI64 address
            node_info.ieee = current_eui64
            network_info.tc_link_key.partner_ieee = current_eui64

        await self._ezsp.write_nwk_frame_counter(network_info.network_key.tx_counter)
        await self._ezsp.write_aps_frame_counter(network_info.tc_link_key.tx_counter)

        use_hashed_tclk = ezsp.ezsp_version > 4

        if use_hashed_tclk and not stack_specific.get("hashed_tclk"):
            # Generate a random default
            network_info.stack_specific.setdefault("ezsp", {})[
                "hashed_tclk"
            ] = os.urandom(16).hex()

        initial_security_state = util.zha_security(
            network_info=network_info,
            use_hashed_tclk=use_hashed_tclk,
        )
        (status,) = await ezsp.setInitialSecurityState(state=initial_security_state)
        assert t.sl_Status.from_ember_status(status) == t.sl_Status.OK

        await ezsp.write_link_keys(network_info.key_table)

        # Set the network settings
        parameters = t.EmberNetworkParameters()
        parameters.panId = t.EmberPanId(network_info.pan_id)
        parameters.extendedPanId = t.EUI64(network_info.extended_pan_id)
        parameters.radioTxPower = (
            t.uint8_t(network_info.tx_power)
            if network_info.tx_power is not None
            else DEFAULT_TX_POWER
        )
        parameters.radioChannel = t.uint8_t(network_info.channel)
        parameters.joinMethod = t.EmberJoinMethod.USE_MAC_ASSOCIATION
        parameters.nwkManagerId = t.EmberNodeId(network_info.nwk_manager_id)
        parameters.nwkUpdateId = t.uint8_t(network_info.nwk_update_id)
        parameters.channels = t.Channels(network_info.channel_mask)

        try:
            await ezsp.formNetwork(parameters=parameters)
        except InvalidTxPower:
            if parameters.radioTxPower == DEFAULT_TX_POWER:
                raise

            # The TX power in a backup comes from the radio that created it and older
            # radios reject values they do not support. The TX power is adjusted again
            # on startup so it is safe to form the network with the default.
            LOGGER.warning(
                "Radio does not support TX power %d dBm, using default of %d dBm",
                parameters.radioTxPower,
                DEFAULT_TX_POWER,
            )
            await ezsp.formNetwork(
                parameters=parameters.replace(radioTxPower=t.uint8_t(DEFAULT_TX_POWER))
            )

        # Write NWK update ID to NVRAM after network formation. This is needed because
        # formNetwork() appears to ignore or reset the nwkUpdateId field
        if network_info.nwk_update_id != 0:
            await ezsp.write_nwk_update_id(network_info.nwk_update_id)

        children_with_nwk_addresses = {
            eui64: network_info.nwk_addresses[eui64]
            for eui64 in network_info.children
            if eui64 in network_info.nwk_addresses
        }

        # Resetting the adapter after writing the child table is important! Otherwise,
        # NVRAM will not be fully re-read, causing issues.
        await ezsp.write_child_data(children_with_nwk_addresses)
        await self._reset()

        await self._ensure_network_running()

        await self._restore_node_desc_mfg_codes()
        await self._restore_route_table(network_info.route_table)

    async def reset_network_info(self):
        await self._ezsp.factory_reset()

        # Green Power tables left by another stack would make the NCP forward and
        # security process GPDFs on its own, zigpy keeps the Sink Table itself
        await self._ezsp.clear_gp_tables()

        # Reset the custom EUI64
        await self._ezsp.reset_custom_eui64()

        # We must reset when NV3 has changed
        await self._reset()

        # The network must be running before we can leave it
        try:
            await self._ensure_network_running()
        except zigpy.exceptions.NetworkNotFormed:
            pass
        else:
            await self._ezsp.leaveNetwork()

    async def _reset(self):
        self._ezsp.stop_ezsp()
        await self._ezsp.startup_reset()
        await self._ezsp.write_config(self.config[CONF_EZSP_CONFIG])

    async def disconnect(self):
        # TODO: how do you shut down the stack?
        self.controller_event.clear()
        self._cancel_node_desc_mfg_codes_retry()

        if self._node_desc_mfg_codes_task is not None:
            self._node_desc_mfg_codes_task.cancel()

        if self._ezsp is not None:
            await self._ezsp.disconnect()
            self._ezsp = None

    async def force_remove(self, dev):
        # This should probably be delivered to the parent device instead
        # of the device itself.
        await self._ezsp.removeDevice(dev.nwk, dev.ieee, dev.ieee)

    def ezsp_callback_handler(self, frame_name, args):
        LOGGER.debug("Received %s frame with %s", frame_name, args)
        if frame_name == "incomingMessageHandler":
            if self._ezsp.ezsp_version >= 14:
                (
                    message_type,
                    aps_frame,
                    nwk,
                    _eui64,
                    binding_index,
                    address_index,
                    lqi,
                    rssi,
                    _timestamp,
                    message,
                ) = args
            else:
                (
                    message_type,
                    aps_frame,
                    lqi,
                    rssi,
                    nwk,
                    binding_index,
                    address_index,
                    message,
                ) = args

            self._handle_frame(
                message_type=message_type,
                aps_frame=aps_frame,
                lqi=lqi,
                rssi=rssi,
                sender=nwk,
                binding_index=binding_index,
                address_index=address_index,
                message=message,
            )
        elif frame_name == "gpepIncomingMessageHandler":
            (
                status,
                gpdLink,
                sequenceNumber,
                addr,
                gpdfSecurityLevel,
                gpdfSecurityKeyType,
                autoCommissioning,
                bidirectionalInfo,
                gpdSecurityFrameCounter,
                gpdCommandId,
                mic,
                proxyTableIndex,
                gpdCommandPayload,
            ) = args

            self._handle_gp_frame(
                status,
                gpdLink,
                sequenceNumber,
                addr,
                gpdfSecurityLevel,
                gpdfSecurityKeyType,
                autoCommissioning,
                bidirectionalInfo,
                gpdSecurityFrameCounter,
                gpdCommandId,
                mic,
                proxyTableIndex,
                gpdCommandPayload,
            )
        elif frame_name == "dGpSentHandler":
            # The NCP reports neither the transmit status nor the GPEP handle: both are
            # always zero. With one GPDF queued at a time, this is the queued one.
            if self._gpdf_sent is not None and not self._gpdf_sent.done():
                self._gpdf_sent.set_result(None)
        elif frame_name == "messageSentHandler":
            if self._ezsp.ezsp_version >= 14:
                (
                    status,
                    message_type,
                    destination,
                    aps_frame,
                    message_tag,
                    message,
                ) = args
            else:
                (
                    message_type,
                    destination,
                    aps_frame,
                    message_tag,
                    status,
                    message,
                ) = args
                status = t.sl_Status.from_ember_status(status)

            self._handle_frame_sent(
                message_type=message_type,
                destination=destination,
                aps_frame=aps_frame,
                message_tag=message_tag,
                status=status,
                message=message,
            )
        elif frame_name == "trustCenterJoinHandler":
            self._handle_tc_join_handler(*args)
        elif frame_name == "incomingRouteRecordHandler":
            self.handle_route_record(*args)
        elif frame_name == "incomingRouteErrorHandler":
            status, nwk = args
            status = t.sl_Status.from_ember_status(status)
            self.handle_route_error(status, nwk)
        elif frame_name == "idConflictHandler":
            self._handle_id_conflict(*args)

    def _handle_frame(
        self,
        message_type: t.EmberIncomingMessageType,
        aps_frame: t.EmberApsFrame,
        lqi: t.uint8_t,
        rssi: t.int8s,
        sender: t.EmberNodeId,
        binding_index: t.uint8_t,
        address_index: t.uint8_t,
        message: bytes,
    ) -> None:
        if message_type == t.EmberIncomingMessageType.INCOMING_BROADCAST:
            dst = zigpy.types.AddrModeAddress(
                addr_mode=zigpy.types.AddrMode.Broadcast,
                address=zigpy.types.BroadcastAddress.ALL_ROUTERS_AND_COORDINATOR,
            )
            self.state.counters[COUNTERS_CTRL][COUNTER_RX_BCAST].increment()
        elif message_type == t.EmberIncomingMessageType.INCOMING_MULTICAST:
            dst = zigpy.types.AddrModeAddress(
                addr_mode=zigpy.types.AddrMode.Group, address=aps_frame.groupId
            )
            self.state.counters[COUNTERS_CTRL][COUNTER_RX_MCAST].increment()
        elif message_type == t.EmberIncomingMessageType.INCOMING_UNICAST:
            dst = zigpy.types.AddrModeAddress(
                addr_mode=zigpy.types.AddrMode.NWK, address=self.state.node_info.nwk
            )
            self.state.counters[COUNTERS_CTRL][COUNTER_RX_UNICAST].increment()
        else:
            LOGGER.debug("Ignoring message type: %r", message_type)
            return

        tx_options = zigpy.types.TransmitOptions.NONE

        if t.EmberApsOption.APS_OPTION_ENCRYPTION in aps_frame.options:
            tx_options |= zigpy.types.TransmitOptions.APS_Encryption

        self.packet_received(
            zigpy.types.ZigbeePacket(
                src=zigpy.types.AddrModeAddress(
                    addr_mode=zigpy.types.AddrMode.NWK,
                    address=sender,
                ),
                src_ep=aps_frame.sourceEndpoint,
                dst=dst,
                dst_ep=aps_frame.destinationEndpoint,
                tsn=aps_frame.sequence,
                profile_id=aps_frame.profileId,
                cluster_id=aps_frame.clusterId,
                data=zigpy.types.SerializableBytes(message),
                tx_options=tx_options,
                lqi=lqi,
                rssi=rssi,
            )
        )

    def _handle_gp_frame(
        self,
        status: t.sl_GpStatus,
        gpd_link: zgp_t.GPPGPDLink,
        sequence_number: t.uint8_t,
        addr: t.EmberGpAddress,
        gpdf_security_level: t.EmberGpSecurityLevel,
        gpdf_security_key_type: t.EmberGpKeyType,
        auto_commissioning: t.Bool,
        bidirectional_info: t.EmberGpBidirectionalInfo,
        gpd_security_frame_counter: t.uint32_t,
        gpd_command_id: t.uint8_t,
        mic: t.uint32_t,
        proxy_table_index: t.uint8_t,
        gpd_command_payload: t.LVBytes,
    ) -> None:
        security_status = GP_SECURITY_STATUSES[type(status), status]

        if security_status in (
            zgp_t.SecurityStatus.AuthFailure,
            zgp_t.SecurityStatus.CounterFailure,
        ):
            LOGGER.debug(
                "Dropping GP frame that failed security processing: %s", status
            )
            return

        security_level = zgp_t.SecurityLevel(gpdf_security_level)
        unprocessed = security_status is zgp_t.SecurityStatus.Unprocessed

        self.gp_packet_received(
            zigpy.types.ZigbeeGpPacket(
                application_id=zgp_t.ApplicationID(addr.applicationId),
                src_id=(
                    addr.source_id
                    if addr.applicationId == zgp_t.ApplicationID.SrcID
                    else None
                ),
                ieee=(
                    addr.gpd_eui64
                    if addr.applicationId == zgp_t.ApplicationID.IEEE
                    else None
                ),
                # The endpoint is only sent by the NCP for IEEE-addressed GPDs
                endpoint=(
                    addr.endpoint
                    if addr.applicationId == zgp_t.ApplicationID.IEEE
                    else None
                ),
                command_id=zgp_t.GPDCommandID(gpd_command_id),
                payload=zigpy.types.SerializableBytes(gpd_command_payload),
                # An unprotected GPDF has no security frame counter and the NCP reports
                # 0xFFFFFFFF, its MAC sequence number takes the place (A.3.3.4.1)
                frame_counter=(
                    t.uint32_t(sequence_number)
                    if security_level is zgp_t.SecurityLevel.NoSecurity
                    else gpd_security_frame_counter
                ),
                security_level=security_level,
                # The NCP only knows the key type if it performed the security
                # processing itself (spec Table 5). Otherwise this field carries the
                # 1-bit `SecurityKey` sub-field off the air, which is not a key type:
                # an `IndividualKey` GPD shows up here as `NWKKey`. An unprotected GPDF
                # has no key, which zigpy expects as `NoKey`.
                security_key_type=(
                    zgp_t.SecurityKeyType(gpdf_security_key_type)
                    if security_status is zgp_t.SecurityStatus.SecuritySuccess
                    else (
                        zgp_t.SecurityKeyType.NoKey
                        if security_status is zgp_t.SecurityStatus.NoSecurity
                        else None
                    )
                ),
                security_status=security_status,
                # A GPDF the NCP did not process is verified and decrypted by zigpy,
                # which needs the MIC and the header fields it authenticates
                mic=mic if unprocessed else None,
                auto_commissioning=bool(auto_commissioning),
                rx_after_tx=(
                    t.EmberGpBidirectionalInfo.RX_AFTER_TX in bidirectional_info
                ),
                individual_key=bool(gpdf_security_key_type) if unprocessed else None,
                # The NCP quantizes the LQI into the two-bit link quality of the GPP-GPD
                # link field with the link cost thresholds of the stack (<48, <64, <80,
                # and above), so only the band is known. Report its upper bound.
                lqi=[47, 63, 79, 255][gpd_link.link_quality],
                rssi=gpd_link.rssi_dbm,
            )
        )

    def _handle_frame_sent(
        self,
        message_type: t.EmberIncomingMessageType,
        destination: t.EmberNodeId,
        aps_frame: t.EmberApsFrame,
        message_tag: int,
        status: t.sl_Status,
        message: bytes,
    ):
        if status == t.sl_Status.OK:
            msg = "success"
        else:
            msg = "failure"

        if message_type in (
            t.EmberOutgoingMessageType.OUTGOING_BROADCAST,
            t.EmberOutgoingMessageType.OUTGOING_BROADCAST_WITH_ALIAS,
        ):
            cnt_name = f"broadcast_tx_{msg}"
        elif message_type in (
            t.EmberOutgoingMessageType.OUTGOING_MULTICAST,
            t.EmberOutgoingMessageType.OUTGOING_MULTICAST_WITH_ALIAS,
        ):
            cnt_name = f"multicast_tx_{msg}"
        elif message_type in (
            t.EmberOutgoingMessageType.OUTGOING_DIRECT,
            t.EmberOutgoingMessageType.OUTGOING_VIA_ADDRESS_TABLE,
        ):
            cnt_name = f"unicast_tx_{msg}"
        elif message_type == t.EmberOutgoingMessageType.OUTGOING_VIA_BINDING:
            cnt_name = f"via_binding_tx_{msg}"
        else:
            cnt_name = f"unknown_msg_type_{msg}"

        pending_tag = (destination, message_tag)

        try:
            future = self._pending_requests[pending_tag]
            future.set_result((status, f"message send {msg}"))
            self.state.counters[COUNTERS_CTRL][cnt_name].increment()
        except KeyError:
            self.state.counters[COUNTERS_CTRL][f"{cnt_name}_unexpected"].increment()
            LOGGER.debug("Unexpected message send notification tag: %s", pending_tag)
        except asyncio.InvalidStateError as exc:
            self.state.counters[COUNTERS_CTRL][f"{cnt_name}_duplicate"].increment()
            LOGGER.debug(
                (
                    "Invalid state on future for message tag %s "
                    "- probably duplicate response: %s"
                ),
                pending_tag,
                exc,
            )

    async def _handle_no_such_device(self, sender: int) -> None:
        """Try to match unknown device by its EUI64 address."""
        status, ieee = await self._ezsp.lookupEui64ByNodeId(nodeId=sender)
        status = t.sl_Status.from_ember_status(status)

        if status == t.sl_Status.OK:
            LOGGER.debug("Found %s ieee for %s sender", ieee, sender)
            self.handle_join(sender, ieee, 0)
            return
        LOGGER.debug("Couldn't look up ieee for %s", sender)

    def _handle_tc_join_handler(
        self,
        nwk: t.EmberNodeId,
        ieee: t.EUI64,
        device_update_status: t.EmberDeviceUpdate,
        decision: t.EmberJoinDecision,
        parent_nwk: t.EmberNodeId,
    ) -> None:
        """Trust Center Join handler."""
        if device_update_status == t.EmberDeviceUpdate.DEVICE_LEFT:
            self.handle_leave(nwk, ieee)
            return

        if device_update_status == t.EmberDeviceUpdate.STANDARD_SECURITY_UNSECURED_JOIN:
            self.create_task(self.cleanup_tc_link_key(ieee), "cleanup_tc_link_key")

        if decision == t.EmberJoinDecision.DENY_JOIN:
            # no point in handling the join if it was denied
            return

        # Firmware with `NODE_DESC_MFG_CODE` lists the device only once it announces
        # itself, so its requests while joining still need the code set for everyone
        mfg_id = IEEE_PREFIX_MFG_ID.get(str(ieee)[:8].upper())

        if mfg_id is not None:
            if self._mfg_id_task and not self._mfg_id_task.done():
                self._mfg_id_task.cancel()
            self._mfg_id_task = asyncio.create_task(self._reset_mfg_id(mfg_id))

        # Unsecured joins and rejoins are unauthenticated: anyone can send one for any
        # EUI64 and the device may never receive the network key. The device's own
        # network-secured Device_annce reports the join once it has the key.
        if device_update_status == t.EmberDeviceUpdate.STANDARD_SECURITY_SECURED_REJOIN:
            self.handle_join(nwk, ieee, parent_nwk)

    async def _reset_mfg_id(self, mfg_id: int) -> None:
        """Resets manufacturer id if was temporary overridden by a joining device."""
        await self._ezsp.setManufacturerCode(code=mfg_id)
        await asyncio.sleep(MFG_ID_RESET_DELAY)
        await self._ezsp.setManufacturerCode(code=DEFAULT_MFG_ID)

    def handle_join(
        self,
        nwk: t.NWK,
        ieee: t.EUI64,
        parent_nwk: t.NWK,
        *,
        handle_rejoin: bool = True,
    ) -> None:
        super().handle_join(nwk, ieee, parent_nwk, handle_rejoin=handle_rejoin)

        device = self.devices.get(ieee)

        # The device that announced an address last owns it
        if isinstance(device, zigpy.device.ZigbeeDevice) and device.nwk == nwk:
            self._node_desc_mfg_codes_owners[t.NWK(nwk)] = device.ieee
            self._node_desc_mfg_codes_left.discard(device.ieee)

        self._sync_node_desc_mfg_codes()

    def handle_leave(self, nwk: t.NWK, ieee: t.EUI64) -> None:
        super().handle_leave(nwk, ieee)

        # Until it announces itself again, also after an address conflict
        self._node_desc_mfg_codes_left.add(ieee)
        self._sync_node_desc_mfg_codes()

    async def _restore_node_desc_mfg_codes(self) -> None:
        """Tell the firmware which devices to answer with their own manufacturer code.

        Some devices, Aqara ones included, check the manufacturer code in the
        coordinator's node descriptor again long after joining and stop working if it
        isn't theirs. The firmware keeps its list in RAM only.
        """
        # A sync left over from before a reset would record a stale list. Changes made
        # while it stops only mark the list dirty, the sync below picks them up.
        self._cancel_node_desc_mfg_codes_retry()
        self._node_desc_mfg_codes_restoring = True

        try:
            task = self._node_desc_mfg_codes_task

            if task is not None:
                task.cancel()
                await asyncio.wait([task])
        finally:
            self._node_desc_mfg_codes_restoring = False

        self._node_desc_mfg_codes_task = None
        self._node_desc_mfg_codes.clear()
        self._node_desc_mfg_codes_full = False

        # The list is empty after an NCP reset, but not after a network restart
        self._node_desc_mfg_codes_clear_all = True
        self._sync_node_desc_mfg_codes()

    def _cancel_node_desc_mfg_codes_retry(self) -> None:
        if self._node_desc_mfg_codes_retry is not None:
            self._node_desc_mfg_codes_retry.cancel()
            self._node_desc_mfg_codes_retry = None

    def _wanted_node_desc_mfg_codes(self) -> list[tuple[t.NWK, int]]:
        """The manufacturer code to answer each address with, latest devices first."""
        self._node_desc_mfg_codes_left &= self.devices.keys()
        devices: dict[t.NWK, list[zigpy.device.ZigbeeDevice]] = {}

        for device in self.devices.values():
            if (
                isinstance(device, zigpy.device.ZigbeeDevice)
                and device.ieee not in self._node_desc_mfg_codes_left
                and device.nwk < zigpy.types.BroadcastAddress.RESERVED_FFF8
            ):
                devices.setdefault(t.NWK(device.nwk), []).append(device)

        # Forget owners that have moved on
        self._node_desc_mfg_codes_owners = {
            nwk: ieee
            for nwk, ieee in self._node_desc_mfg_codes_owners.items()
            if any(device.ieee == ieee for device in devices.get(nwk, []))
        }

        wanted = []

        for nwk, candidates in devices.items():
            # A device that left without telling us keeps its address in the database
            owner = self._node_desc_mfg_codes_owners.get(nwk)
            owners = [d for d in candidates if d.ieee == owner] or candidates

            for device in owners:
                mfg_id = IEEE_PREFIX_MFG_ID.get(str(device.ieee)[:8].upper())

                if mfg_id is not None:
                    wanted.append((nwk, mfg_id, device.last_seen or 0))
                    break

        wanted.sort(key=lambda entry: entry[2], reverse=True)

        return [(nwk, mfg_id) for nwk, mfg_id, _ in wanted]

    def _sync_node_desc_mfg_codes(self) -> None:
        """Bring the firmware's list up to date with the known devices."""
        if (
            self._ezsp is None
            or FirmwareFeatures.NODE_DESC_MFG_CODE not in self._ezsp._xncp_features
        ):
            return

        self._node_desc_mfg_codes_dirty = True

        if self._node_desc_mfg_codes_restoring:
            return

        if (
            self._node_desc_mfg_codes_task is None
            or self._node_desc_mfg_codes_task.done()
        ):
            self._cancel_node_desc_mfg_codes_retry()
            self._node_desc_mfg_codes_task = self.create_task(
                self._sync_node_desc_mfg_codes_task(), "node_desc_mfg_codes"
            )

    async def _sync_node_desc_mfg_codes_task(self) -> None:
        ok = True

        # Changes made while a sync runs are picked up by another pass
        while self._node_desc_mfg_codes_dirty:
            self._node_desc_mfg_codes_dirty = False
            ok = await self._sync_node_desc_mfg_codes_once()

        if not ok and self._ezsp is not None:
            self._node_desc_mfg_codes_retry = asyncio.get_running_loop().call_later(
                NODE_DESC_MFG_CODE_RETRY_DELAY, self._sync_node_desc_mfg_codes
            )

    async def _sync_node_desc_mfg_codes_once(self) -> bool:
        """Send the differences to the firmware. Returns False if any failed."""
        listed = self._node_desc_mfg_codes

        if self._node_desc_mfg_codes_clear_all:
            if self._ezsp is None:
                return True

            try:
                await self._ezsp.xncp_clear_all_node_desc_mfg_codes()
            except Exception as exc:
                # Nothing is listed until this works
                log = (
                    LOGGER.debug if self._node_desc_mfg_codes_warned else LOGGER.warning
                )
                log("Failed to clear the manufacturer codes: %r", exc)
                self._node_desc_mfg_codes_warned = True
                return False

            self._node_desc_mfg_codes_clear_all = False
            self._node_desc_mfg_codes_warned = False
            self._node_desc_mfg_codes_full = False
            listed.clear()

        wanted = self._wanted_node_desc_mfg_codes()
        wanted_nwks = {nwk for nwk, _ in wanted}
        ok = True

        for nwk in [nwk for nwk in listed if nwk not in wanted_nwks]:
            if self._ezsp is None:
                return True

            try:
                await self._ezsp.xncp_clear_node_desc_mfg_code(nwk)
            except Exception as exc:
                LOGGER.debug("Failed to clear the code for 0x%04X: %r", nwk, exc)
                ok = False
            else:
                listed.pop(nwk, None)
                self._node_desc_mfg_codes_full = False

        for nwk, mfg_id in wanted:
            if listed.get(nwk) == mfg_id:
                continue

            # A full list stays full until an entry is cleared
            if self._node_desc_mfg_codes_full or self._ezsp is None:
                break

            try:
                await self._ezsp.xncp_set_node_desc_mfg_code(nwk, mfg_id)
            except XncpStatusError as exc:
                if exc.status not in (
                    XncpStatus.SL_STATUS_FULL,
                    XncpStatus.EMBER_TABLE_FULL,
                ):
                    LOGGER.debug(
                        "Failed to set the code for 0x%04X to 0x%04X: %r",
                        nwk,
                        mfg_id,
                        exc,
                    )
                    ok = False
                    continue

                LOGGER.warning(
                    "The firmware's list of %d devices to answer with their own"
                    " manufacturer code is full",
                    len(listed),
                )
                self._node_desc_mfg_codes_full = True
            except Exception as exc:
                LOGGER.debug(
                    "Failed to set the code for 0x%04X to 0x%04X: %r", nwk, mfg_id, exc
                )
                ok = False

                # The firmware may have set it anyway, clear it if it's not wanted later
                listed.setdefault(nwk, None)
            else:
                listed[nwk] = mfg_id

        return ok

    async def energy_scan(
        self, channels: t.Channels, duration_exp: int, count: int
    ) -> dict[int, float]:
        all_results = {}

        for _ in range(count):
            channels_to_scan = set(channels)

            # XXX: RCP firmware sometimes performs a partial scan and returns early
            # XXX: NCP firmware sometimes returns scan results twice
            while channels_to_scan:
                results = await self._ezsp.startScan(
                    scanType=t.EzspNetworkScanType.ENERGY_SCAN,
                    channelMask=t.Channels.from_channel_list(channels_to_scan),
                    duration=duration_exp,
                )

                for channel, rssi in results:
                    all_results.setdefault(channel, []).append(rssi)
                    channels_to_scan.discard(channel)

        # Remap RSSI to Energy
        return {
            channel: util.map_rssi_to_energy(statistics.mean(all_results[channel]))
            for channel in list(channels)
        }

    async def _network_scan(
        self, channels: t.Channels, duration_exp: int
    ) -> AsyncGenerator[zigpy.types.NetworkBeacon]:
        """Scans for networks and yields network beacons."""
        queue = asyncio.Queue()

        with self._ezsp.callback_for_commands(
            {"networkFoundHandler", "scanCompleteHandler"},
            callback=lambda command, response: queue.put_nowait((command, response)),
        ):
            # XXX: replace with normal command invocation once overload is removed
            (status,) = await self._ezsp._command(
                "startScan",
                scanType=t.EzspNetworkScanType.ACTIVE_SCAN,
                channelMask=channels,
                duration=duration_exp,
            )

            if t.sl_Status.from_ember_status(status) != t.sl_Status.OK:
                raise ControllerError(f"Failed to start scan: {status!r}")

            while True:
                command, response = await queue.get()

                if command == "scanCompleteHandler":
                    break

                (networkFound, lastHopLqi, lastHopRssi) = response

                yield zigpy.types.NetworkBeacon(
                    pan_id=networkFound.panId,
                    extended_pan_id=networkFound.extendedPanId,
                    channel=networkFound.channel,
                    nwk_update_id=networkFound.nwkUpdateId,
                    permit_joining=bool(networkFound.allowingJoin),
                    stack_profile=networkFound.stackProfile,
                    lqi=lastHopLqi,
                    rssi=lastHopRssi,
                )

    def _check_status(self, status: t.sl_Status | t.EmberStatus) -> None:
        if t.sl_Status.from_ember_status(status) != t.sl_Status.OK:
            raise ControllerError(f"Command failed: {status!r}")

    async def _packet_capture(self, channel: int):
        (status,) = await self._ezsp.mfglibStart(rxCallback=True)
        self._check_status(status)

        try:
            await self._packet_capture_change_channel(channel=channel)
            assert self._packet_capture_channel is not None

            queue = asyncio.Queue()

            with self._ezsp.callback_for_commands(
                {"mfglibRxHandler"},
                callback=lambda _, response: queue.put_nowait(
                    (datetime.now(UTC), response)
                ),
            ):
                while True:
                    timestamp, (linkQuality, rssi, packetContents) = await queue.get()

                    # The last two bytes are not a FCS
                    packetContents = packetContents[:-2]

                    yield zigpy.types.CapturedPacket(
                        timestamp=timestamp,
                        rssi=rssi,
                        lqi=linkQuality,
                        channel=self._packet_capture_channel,
                        data=packetContents,
                    )
        finally:
            (status,) = await self._ezsp.mfglibEnd()
            self._check_status(status)

    async def _packet_capture_change_channel(self, channel: int):
        (status,) = await self._ezsp.mfglibSetChannel(channel=channel)
        self._check_status(status)
        self._packet_capture_channel = channel

    async def send_packet(self, packet: zigpy.types.ZigbeePacket) -> None:
        if not self.is_controller_running:
            raise ControllerError("ApplicationController is not running")

        LOGGER.debug("Sending packet %r", packet)

        try:
            device = self.get_device_with_address(packet.dst)
        except (KeyError, ValueError):
            device = None

        if packet.dst.addr_mode == zigpy.types.AddrMode.IEEE:
            LOGGER.warning("IEEE addressing is not supported, falling back to NWK")

            if device is None:
                raise ValueError(f"Cannot find device with ieee {packet.dst.address}")

            packet = packet.replace(
                dst=zigpy.types.AddrModeAddress(
                    addr_mode=zigpy.types.AddrMode.NWK, address=device.nwk
                )
            )

        aps_frame = t.EmberApsFrame()
        aps_frame.sequence = t.uint8_t(packet.tsn)
        aps_frame.profileId = t.uint16_t(packet.profile_id)
        aps_frame.clusterId = t.uint16_t(packet.cluster_id)
        aps_frame.sourceEndpoint = t.uint8_t(packet.src_ep)
        aps_frame.destinationEndpoint = t.uint8_t(packet.dst_ep or 0)
        aps_frame.options = t.EmberApsOption.APS_OPTION_NONE

        if packet.dst.addr_mode == zigpy.types.AddrMode.Group:
            aps_frame.groupId = t.uint16_t(packet.dst.address)
        else:
            aps_frame.groupId = t.uint16_t(0x0000)

        if self.config[zigpy.config.CONF_SOURCE_ROUTING]:
            # Concentrator/source-routing uses address discovery; also keep AODV
            # route discovery as a fallback for destinations that aren't yet in
            # the NCP's source-route table (e.g. immediately after startup,
            # before the first MTORR has propagated). Mirrors what
            # zigbee-herdsman's ember adapter does for the same reason.
            aps_frame.options |= (
                t.EmberApsOption.APS_OPTION_ENABLE_ADDRESS_DISCOVERY
                | t.EmberApsOption.APS_OPTION_ENABLE_ROUTE_DISCOVERY
            )
        elif zigpy.types.TransmitOptions.FORCE_ROUTE_DISCOVERY in packet.tx_options:
            # Forcing route discovery requires retrying
            aps_frame.options |= t.EmberApsOption.APS_OPTION_FORCE_ROUTE_DISCOVERY
            aps_frame.options |= t.EmberApsOption.APS_OPTION_RETRY
        else:
            aps_frame.options |= t.EmberApsOption.APS_OPTION_ENABLE_ROUTE_DISCOVERY

        if zigpy.types.TransmitOptions.APS_Encryption in packet.tx_options:
            aps_frame.options |= t.EmberApsOption.APS_OPTION_ENCRYPTION

        if packet.alias_src is not None:
            if packet.dst.addr_mode not in (
                zigpy.types.AddrMode.Group,
                zigpy.types.AddrMode.Broadcast,
            ):
                raise ValueError(
                    f"Only broadcasts and multicasts can be sent with an alias: {packet}"
                )

            # The alias NWK sequence number is also the APS counter
            aps_frame.options |= t.EmberApsOption.APS_OPTION_USE_ALIAS_SEQUENCE_NUMBER

        extended_timeout = packet.extended_timeout

        # EmberZNet requires retrying to enable APS ACKs
        if (
            zigpy.types.TransmitOptions.ACK in packet.tx_options
            and packet.dst.addr_mode == zigpy.types.AddrMode.NWK
        ):
            aps_frame.options |= t.EmberApsOption.APS_OPTION_RETRY

            # We disable extended timeout if we enable ACKs
            extended_timeout = False

        async with self._limit_concurrency(priority=packet.priority):
            message_tag = self.get_sequence()
            pending_tag = (packet.dst.address, message_tag)

            if pending_tag in self._pending_requests:
                raise zigpy.exceptions.DeliveryError(
                    f"Packet with tag {pending_tag} is already pending, cannot send"
                )

            future = self._pending_requests[pending_tag] = asyncio.Future()

            try:
                async with self._req_lock:
                    data = packet.data.serialize()

                    if packet.dst.addr_mode == zigpy.types.AddrMode.NWK:
                        # Manual source routes are installed through XNCP; native
                        # source routes cannot be folded into the combined command
                        use_manual_source_route = (
                            packet.source_route is not None
                            and (
                                FirmwareFeatures.MANUAL_SOURCE_ROUTE
                                in self._ezsp._xncp_features
                            )
                            and self.config[CONF_BELLOWS_CONFIG][
                                CONF_MANUAL_SOURCE_ROUTING
                            ]
                        )

                        # XNCP combined unicasts can fail in a few ways so it's simpler
                        # to prepare the request in advance
                        xncp_unicast = None

                        if (
                            FirmwareFeatures.COMBINED_SEND in self._ezsp._xncp_features
                            and (packet.source_route is None or use_manual_source_route)
                        ):
                            try:
                                xncp_unicast = self._ezsp.xncp_prepare_unicast(
                                    destination=packet.dst.address,
                                    aps_frame=aps_frame,
                                    message_tag=message_tag,
                                    data=data,
                                    source_route=(
                                        packet.source_route
                                        if use_manual_source_route
                                        else None
                                    ),
                                    extended_timeout=(
                                        (device.ieee, extended_timeout)
                                        if device is not None
                                        else None
                                    ),
                                )
                            except PayloadTooLongError:
                                xncp_unicast = None

                        if xncp_unicast is not None:
                            status, _ = await self._ezsp.xncp_send_unicast(xncp_unicast)
                        else:
                            if device is not None:
                                await self._ezsp.set_extended_timeout(
                                    nwk=device.nwk,
                                    ieee=device.ieee,
                                    extended_timeout=extended_timeout,
                                )

                            if packet.source_route is not None:
                                if use_manual_source_route:
                                    await self._ezsp.xncp_set_manual_source_route(
                                        destination=packet.dst.address,
                                        route=packet.source_route,
                                    )
                                else:
                                    await self._ezsp.set_source_route(
                                        nwk=packet.dst.address,
                                        relays=packet.source_route,
                                    )

                            status, _ = await self._ezsp.send_unicast(
                                nwk=packet.dst.address,
                                aps_frame=aps_frame,
                                message_tag=message_tag,
                                data=data,
                            )
                    elif packet.dst.addr_mode == zigpy.types.AddrMode.Group:
                        status, _ = await self._ezsp.send_multicast(
                            aps_frame=aps_frame,
                            radius=packet.radius,
                            non_member_radius=packet.non_member_radius,
                            message_tag=message_tag,
                            data=data,
                            alias=packet.alias_src,
                            alias_seq=packet.alias_seq,
                        )
                    elif packet.dst.addr_mode == zigpy.types.AddrMode.Broadcast:
                        status, _ = await self._ezsp.send_broadcast(
                            address=packet.dst.address,
                            aps_frame=aps_frame,
                            radius=packet.radius,
                            message_tag=message_tag,
                            aps_sequence=packet.tsn,
                            data=data,
                            alias=packet.alias_src,
                            alias_seq=packet.alias_seq,
                        )

                if status != t.sl_Status.OK:
                    raise zigpy.exceptions.DeliveryError(
                        f"Failed to enqueue message: {status!r}", status
                    )

                # Only throw a delivery exception for packets sent with NWK addressing.
                # https://github.com/home-assistant/core/issues/79832
                # Broadcasts/multicasts don't have ACKs or confirmations either.
                if packet.dst.addr_mode != zigpy.types.AddrMode.NWK:
                    return

                # Wait for `messageSentHandler` message
                async with asyncio_timeout(
                    MESSAGE_SEND_TIMEOUT_MAINS
                    if not packet.extended_timeout
                    else MESSAGE_SEND_TIMEOUT_BATTERY
                ):
                    send_status, _ = await future

                if t.sl_Status.from_ember_status(send_status) != t.sl_Status.OK:
                    raise zigpy.exceptions.DeliveryError(
                        f"Failed to deliver message: {send_status!r}", send_status
                    )
            finally:
                del self._pending_requests[pending_tag]

    async def _close_join_window(self) -> None:
        if self._join_window is None:
            return

        window = self._join_window
        self._join_window = None

        window.timer.cancel()
        window.close_event.set()

        # The window task always runs to completion so cleanup is never interrupted
        await asyncio.wait([window.task])

    async def _open_join_window(
        self, time_s: int, link_keys: dict[t.EUI64, t.KeyData] | None = None
    ) -> None:
        loop = asyncio.get_running_loop()
        window = self._join_window

        # Reopening the window would briefly reject joins, extend it instead
        if (
            window is not None
            and not window.close_event.is_set()
            and window.link_keys == link_keys
        ):
            window.timer.cancel()

            # The NCP drops transient keys a fixed time after they are added
            # (`CONFIG_TRANSIENT_KEY_TIMEOUT_S`), re-add them to cover the extension
            try:
                await self._ezsp.refresh_join_link_keys(link_keys=link_keys)
            except BaseException:
                # The window has no timer anymore, close it instead of leaking it
                await self._close_join_window()
                raise

            window.timer = loop.call_later(
                time_s + JOIN_WINDOW_GRACE_S, window.close_event.set
            )
            return

        await self._close_join_window()

        stack = contextlib.AsyncExitStack()
        await stack.enter_async_context(self._ezsp.allow_joins(link_keys=link_keys))
        close_event = asyncio.Event()

        async def join_window() -> None:
            async with stack:
                await close_event.wait()

        self._join_window = JoinWindow(
            link_keys=link_keys,
            close_event=close_event,
            timer=loop.call_later(time_s + JOIN_WINDOW_GRACE_S, close_event.set),
            task=self.create_task(join_window(), "join_window"),
        )

    async def permit(self, time_s: int = 60, node: t.EmberNodeId = None) -> None:
        """Permit joining."""
        async with self._join_window_lock:
            if time_s == 0:
                await self._close_join_window()
            else:
                await self._open_join_window(time_s)

            await super().permit(time_s, node)

    def permit_ncp(self, time_s=60):
        assert 0 <= time_s <= 254
        return self._ezsp.permitJoining(time_s)

    async def permit_with_link_key(
        self, node: t.EUI64, link_key: t.KeyData, time_s: int = 60
    ) -> None:
        """Permits a new device to join with the given IEEE and link key."""
        async with self._join_window_lock:
            await self._open_join_window(time_s, link_keys={node: link_key})
            await super().permit(time_s)

    async def _subscribe_to_multicast_group(
        self, group_id: zigpy.types.Group, endpoint_id: int
    ) -> None:
        """Ask the coordinator firmware to subscribe to a group, if needed."""
        if self._multicast is None:
            return None

        await self._multicast.subscribe(group_id=group_id, endpoint_id=endpoint_id)

    async def _unsubscribe_from_multicast_group(
        self, group_id: zigpy.types.Group, endpoint_id: int
    ) -> None:
        """Ask the coordinator firmware to unsubscribe from a group, if needed."""
        if self._multicast is None:
            return None

        await self._multicast.unsubscribe(group_id=group_id, endpoint_id=endpoint_id)

    async def _send_gpdf(
        self,
        *,
        target: zgp_t.SrcID | tuple[zigpy.types.EUI64, int] | None,
        command_id: zgp_t.GPDCommandID,
        payload: bytes,
        channel: int,
        lifetime: timedelta,
    ) -> None:
        """Send a GPDF from the NCP in its GPD's next receive window."""
        # The NCP only transmits on the operational channel, outside of a GP channel
        # delivery scan
        if channel != self.state.network_info.channel:
            raise zigpy.exceptions.DeliveryError(
                f"Cannot send a GPDF on channel {channel}"
            )

        # A Maintenance frame is queued for SrcID 0 (A.1.5.2.2)
        match target:
            case None:
                addr = t.EmberGpAddress(
                    applicationId=zgp_t.ApplicationID.SrcID,
                    source_id=zgp_t.SrcID(0x00000000),
                    source_id_padding=0,
                    endpoint=0,
                )
            case (ieee, endpoint):
                addr = t.EmberGpAddress(
                    applicationId=zgp_t.ApplicationID.IEEE,
                    gpd_eui64=ieee,
                    endpoint=endpoint,
                )
            case _:
                addr = t.EmberGpAddress(
                    applicationId=zgp_t.ApplicationID.SrcID,
                    source_id=target,
                    source_id_padding=target,
                    endpoint=0,
                )

        # The NCP never expires a queued GPDF, which would block every other GPD, so the
        # GPDF is removed once `lifetime` is up
        async with self._gpdf_lock:
            self._gpdf_sent = asyncio.get_running_loop().create_future()

            try:
                (status,) = await self._ezsp.dGpSend(
                    action=True,
                    useCca=False,
                    addr=addr,
                    gpdCommandId=command_id,
                    gpdAsdu=payload,
                    gpepHandle=0,
                    # The NCP ignores this, the lifetime is enforced here
                    gpTxQueueEntryLifetimeMs=min(
                        lifetime // timedelta(milliseconds=1), 0xFFFF
                    ),
                )

                if t.sl_Status.from_ember_status(status) != t.sl_Status.OK:
                    raise zigpy.exceptions.DeliveryError(
                        f"Failed to queue GPDF: {status!r}"
                    )

                try:
                    async with asyncio_timeout(lifetime.total_seconds()):
                        await asyncio.shield(self._gpdf_sent)
                except TimeoutError:
                    if await self._remove_gpdf(addr):
                        raise zigpy.exceptions.DeliveryError(
                            "GPD did not listen before the GPDF expired"
                        ) from None

                    # Not finding it means the GPD took it meanwhile. Its report must
                    # not complete the next GPDF.
                    try:
                        async with asyncio_timeout(GPDF_SENT_GRACE_S):
                            await self._gpdf_sent
                    except TimeoutError:
                        raise zigpy.exceptions.DeliveryError(
                            "NCP dropped the GPDF"
                        ) from None
            finally:
                self._gpdf_sent = None

    async def _remove_gpdf(self, addr: t.EmberGpAddress) -> bool:
        """Remove the GPDF queued for a GPD, returning whether the NCP still held it."""
        (status,) = await self._ezsp.dGpSend(
            action=False,
            useCca=False,
            addr=addr,
            gpdCommandId=0x00,
            gpdAsdu=b"",
            gpepHandle=0,
            gpTxQueueEntryLifetimeMs=0,
        )

        return t.sl_Status.from_ember_status(status) == t.sl_Status.OK

    def _handle_id_conflict(self, nwk: t.EmberNodeId) -> None:
        LOGGER.warning("NWK conflict is reported for 0x%04x", nwk)
        self.state.counters[COUNTERS_CTRL][COUNTER_NWK_CONFLICTS].increment()
        for device in self.devices.values():
            if device.nwk != nwk:
                continue
            LOGGER.warning(
                "Found %s device for 0x%04x NWK conflict: %s %s",
                device.ieee,
                nwk,
                device.manufacturer,
                device.model,
            )
            self.handle_leave(nwk, device.ieee)

    async def _watchdog_loop(self):
        self._watchdog_failures = 0
        self._watchdog_feed_counter = 0
        await super()._watchdog_loop()

    async def _watchdog_feed(self):
        try:
            if self._ezsp.ezsp_version == 4:
                await self._ezsp.nop()
            else:
                counters = self.state.counters[COUNTERS_EZSP]
                self._watchdog_feed_counter += 1

                remainder = (
                    self._watchdog_feed_counter
                    % EZSP_COUNTERS_CLEAR_IN_WATCHDOG_PERIODS
                )

                if remainder > 0:
                    current_counters = await self._ezsp.read_counters()
                else:
                    current_counters = await self._ezsp.read_and_clear_counters()

                for cnt_type, value in current_counters.items():
                    counters[cnt_type.name[8:]].update(value)

                if remainder == 0:
                    counters.reset()

                free_buffers = await self._get_free_buffers()
                if free_buffers is not None:
                    cnt = counters[COUNTER_EZSP_BUFFERS]
                    cnt._raw_value = free_buffers
                    cnt._last_reset_value = 0

                LOGGER.debug("%s", counters)
        except (TimeoutError, EzspError) as exc:
            # TODO: converted Silvercrest gateways break without this
            LOGGER.warning("Watchdog heartbeat timeout: %s", repr(exc))
            self._watchdog_failures += 1
            if self._watchdog_failures > MAX_WATCHDOG_FAILURES:
                self.state.counters[COUNTERS_CTRL][COUNTER_WATCHDOG].increment()
                raise
        else:
            self._watchdog_failures = 0

        # Picks up devices removed without leaving the network
        self._sync_node_desc_mfg_codes()

    async def _get_free_buffers(self) -> int | None:
        status, value = await self._ezsp.getValue(
            valueId=t.EzspValueId.VALUE_FREE_BUFFERS
        )

        if status != t.EzspStatus.SUCCESS:
            return None

        buffers = int.from_bytes(value, byteorder="little")

        LOGGER.debug("Free buffers status %s, value: %s", status, buffers)
        return buffers

    def handle_route_record(
        self,
        nwk: t.EmberNodeId,
        ieee: t.EUI64,
        lqi: t.uint8_t,
        rssi: t.int8s,
        relays: t.LVList[t.EmberNodeId],
    ) -> None:
        LOGGER.debug(
            "Processing route record request: %s", (nwk, ieee, lqi, rssi, relays)
        )
        self.handle_relays(nwk=nwk, relays=relays)

    def handle_route_error(self, status: t.sl_Status, nwk: t.EmberNodeId) -> None:
        LOGGER.debug("Processing route error: status=%s, nwk=%s", status, nwk)
