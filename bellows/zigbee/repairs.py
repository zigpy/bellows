"""Coordinator state repairs."""

import logging

import zigpy.types

from bellows.exception import InvalidCommandError
from bellows.ezsp import EZSP
import bellows.types as t

LOGGER = logging.getLogger(__name__)


async def fix_invalid_tclk_partner_ieee(ezsp: EZSP) -> bool:
    """Fix invalid TCLK partner IEEE address."""
    (ieee,) = await ezsp.getEui64()
    ieee = zigpy.types.EUI64(ieee)

    (status, state) = await ezsp.getCurrentSecurityState()
    assert t.sl_Status.from_ember_status(status) == t.sl_Status.OK

    if state.trustCenterLongAddress == ieee:
        return False

    LOGGER.warning(
        "Fixing invalid TCLK partner IEEE (%s => %s)",
        state.trustCenterLongAddress,
        ieee,
    )

    try:
        rsp = await ezsp.getTokenData(
            token=t.NV3KeyId.NVM3KEY_STACK_TRUST_CENTER, index=0
        )
        assert t.sl_Status.from_ember_status(rsp.status) == t.sl_Status.OK
    except (InvalidCommandError, AttributeError, AssertionError):
        LOGGER.warning("NV3 interface not available in this firmware, please upgrade!")
        return False

    token, remaining = t.NV3StackTrustCenterToken.deserialize(rsp.value)
    assert not remaining
    assert token.eui64 == state.trustCenterLongAddress

    (status,) = await ezsp.setTokenData(
        token=t.NV3KeyId.NVM3KEY_STACK_TRUST_CENTER,
        index=0,
        token_data=token.replace(eui64=ieee).serialize(),
    )
    assert t.sl_Status.from_ember_status(status) == t.sl_Status.OK

    return True


async def fix_duplicate_children(ezsp: EZSP) -> bool:
    """Remove duplicate child table entries left behind by a restore."""

    # When the network starts, the stack counts every child entry it loaded from NVRAM,
    # duplicates included. The count is zero until the network is running.
    (child_count, _, _) = await ezsp.getParentChildParameters()

    if child_count == 0:
        return False

    (status, max_children) = await ezsp.getConfigurationValue(
        configId=t.EzspConfigId.CONFIG_MAX_END_DEVICE_CHILDREN
    )
    assert t.sl_Status.from_ember_status(status) == t.sl_Status.OK

    seen: set[t.EUI64] = set()
    valid_entries = 0
    fixed = False

    for index in range(max_children):
        # Every loaded entry has been seen, the rest of the table is unused
        if valid_entries == child_count:
            break

        try:
            rsp = await ezsp.getTokenData(
                token=t.NV3KeyId.NVM3KEY_STACK_CHILD_TABLE, index=index
            )
            assert t.sl_Status.from_ember_status(rsp.status) == t.sl_Status.OK
        except (InvalidCommandError, AttributeError, AssertionError):
            LOGGER.debug(
                "NV3 interface not available in this firmware, please upgrade!"
            )
            return fixed

        entry, remaining = t.NV3ChildTableEntry.deserialize(rsp.value)
        assert not remaining

        # The stack only loads entries with a valid node ID on startup. Erased entries
        # keep their EUI64, so they must not count as duplicates.
        if not 0x0000 < entry.id < 0xFFF8:
            continue

        valid_entries += 1

        # The stack's child lookups find the lowest index first, so keep that one
        if entry.eui64 not in seen:
            seen.add(entry.eui64)
            continue

        LOGGER.warning(
            "Removing duplicate child %s (%s) at index %d", entry.eui64, entry.id, index
        )

        # This is how the stack itself erases a child entry
        (status,) = await ezsp.setTokenData(
            token=t.NV3KeyId.NVM3KEY_STACK_CHILD_TABLE,
            index=index,
            token_data=entry.replace(id=t.NWK(0x0000)).serialize(),
        )
        assert t.sl_Status.from_ember_status(status) == t.sl_Status.OK

        fixed = True

    return fixed


async def update_tx_power(ezsp: EZSP, tx_power: int) -> bool:
    """Persist transmit power in NVRAM."""

    try:
        rsp = await ezsp.getTokenData(token=t.NV3KeyId.NVM3KEY_STACK_NODE_DATA, index=0)
        assert t.sl_Status.from_ember_status(rsp.status) == t.sl_Status.OK
    except (InvalidCommandError, AttributeError, AssertionError):
        LOGGER.debug("NV3 interface not available in this firmware, please upgrade!")
        return False

    token, remaining = t.NV3StackNodeData.deserialize(rsp.value)
    assert not remaining

    # No point in writing to NVRAM if the TX power is correct
    if token.radioTxPower == tx_power:
        return False

    status, node_type, nwk_params = await ezsp.getNetworkParameters()
    assert t.sl_Status.from_ember_status(status) == t.sl_Status.OK

    # Sanity check
    assert token.panId == nwk_params.panId
    assert token.radioFreqChannel == nwk_params.radioChannel
    assert token.stackProfile == 0x02
    assert token.nodeType == node_type
    assert token.extendedPanId == nwk_params.extendedPanId

    (status,) = await ezsp.setTokenData(
        token=t.NV3KeyId.NVM3KEY_STACK_NODE_DATA,
        index=0,
        token_data=token.replace(radioTxPower=tx_power).serialize(),
    )
    assert t.sl_Status.from_ember_status(status) == t.sl_Status.OK

    LOGGER.debug("Persisted TX power %d to NVRAM", tx_power)

    return True
