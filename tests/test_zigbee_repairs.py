"""Test network state repairs."""

import logging
from unittest.mock import AsyncMock, call

import pytest

from bellows.exception import InvalidCommandError
from bellows.ezsp import EZSP
from bellows.ezsp.v9.commands import GetTokenDataRsp
import bellows.types as t
from bellows.zigbee import repairs

from tests.test_ezsp import ezsp_f, make_connected_ezsp


@pytest.fixture
def ezsp_tclk_f(ezsp_f: EZSP) -> EZSP:
    """Mock an EZSP instance with a valid TCLK."""
    ezsp_f.getEui64 = AsyncMock(
        return_value=[t.EUI64.convert("AA:AA:AA:AA:AA:AA:AA:AA")]
    )
    ezsp_f.getTokenData = AsyncMock(side_effect=InvalidCommandError())
    ezsp_f.getCurrentSecurityState = AsyncMock(
        return_value=[
            t.EmberStatus.SUCCESS,
            t.EmberCurrentSecurityState(
                bitmask=(
                    t.EmberCurrentSecurityBitmask.GLOBAL_LINK_KEY
                    | t.EmberCurrentSecurityBitmask.HAVE_TRUST_CENTER_LINK_KEY
                    | 224
                ),
                trustCenterLongAddress=t.EUI64.convert("AA:AA:AA:AA:AA:AA:AA:AA"),
            ),
        ]
    )
    return ezsp_f


async def test_fix_invalid_tclk_noop(ezsp_tclk_f: EZSP, caplog) -> None:
    """Test that the TCLK is not rewritten unnecessarily."""

    ezsp_tclk_f.getEui64.return_value[0] = t.EUI64.convert("AA:AA:AA:AA:AA:AA:AA:AA")
    ezsp_tclk_f.getCurrentSecurityState.return_value[
        1
    ].trustCenterLongAddress = t.EUI64.convert("AA:AA:AA:AA:AA:AA:AA:AA")

    with caplog.at_level(logging.WARNING):
        assert await repairs.fix_invalid_tclk_partner_ieee(ezsp_tclk_f) is False

    assert "Fixing invalid TCLK" not in caplog.text


async def test_fix_invalid_tclk_old_firmware(ezsp_tclk_f: EZSP, caplog) -> None:
    """Test that the TCLK is not rewritten when the firmware is too old."""

    ezsp_tclk_f.getTokenData = AsyncMock(side_effect=InvalidCommandError())
    ezsp_tclk_f.getEui64.return_value[0] = t.EUI64.convert("AA:AA:AA:AA:AA:AA:AA:AA")
    ezsp_tclk_f.getCurrentSecurityState.return_value[
        1
    ].trustCenterLongAddress = t.EUI64.convert("BB:BB:BB:BB:BB:BB:BB:BB")

    with caplog.at_level(logging.WARNING):
        assert await repairs.fix_invalid_tclk_partner_ieee(ezsp_tclk_f) is False

    assert "Fixing invalid TCLK" in caplog.text
    assert "NV3 interface not available in this firmware" in caplog.text


async def test_fix_invalid_tclk(ezsp_tclk_f: EZSP, caplog) -> None:
    """Test that the TCLK is not rewritten when the firmware is too old."""

    ezsp_tclk_f.setTokenData = AsyncMock(return_value=[t.EmberStatus.SUCCESS])
    ezsp_tclk_f.getTokenData = AsyncMock(
        return_value=GetTokenDataRsp(
            status=t.EmberStatus.SUCCESS,
            value=t.NV3StackTrustCenterToken(
                mode=228,
                eui64=t.EUI64.convert("BB:BB:BB:BB:BB:BB:BB:BB"),
                key=t.KeyData.convert(
                    "21:8e:df:b8:50:a0:4a:b6:8b:c6:10:25:bc:4e:93:6a"
                ),
            ).serialize(),
        )
    )
    ezsp_tclk_f.getEui64.return_value[0] = t.EUI64.convert("AA:AA:AA:AA:AA:AA:AA:AA")
    ezsp_tclk_f.getCurrentSecurityState.return_value[
        1
    ].trustCenterLongAddress = t.EUI64.convert("BB:BB:BB:BB:BB:BB:BB:BB")

    with caplog.at_level(logging.WARNING):
        assert await repairs.fix_invalid_tclk_partner_ieee(ezsp_tclk_f) is True

    assert "Fixing invalid TCLK" in caplog.text
    assert "NV3 interface not available in this firmware" not in caplog.text

    assert ezsp_tclk_f.setTokenData.mock_calls == [
        call(
            token=t.NV3KeyId.NVM3KEY_STACK_TRUST_CENTER,
            index=0,
            token_data=t.NV3StackTrustCenterToken(
                mode=228,
                eui64=t.EUI64.convert("AA:AA:AA:AA:AA:AA:AA:AA"),
                key=t.KeyData.convert(
                    "21:8e:df:b8:50:a0:4a:b6:8b:c6:10:25:bc:4e:93:6a"
                ),
            ).serialize(),
        )
    ]


@pytest.mark.parametrize("version", EZSP._BY_VERSION)
@pytest.mark.parametrize("has_library", [(True, False)])
async def test_fix_invalid_tclk_all_versions(
    version: int, has_library: bool, ezsp_tclk_f: EZSP, caplog
) -> None:
    """Test that the TCLK is fixed (or not) on all versions."""

    ezsp = await make_connected_ezsp(version=version)

    fw_has_token_interface = hasattr(ezsp, "setTokenData")

    if fw_has_token_interface:
        ezsp.setTokenData = AsyncMock(return_value=[t.EmberStatus.SUCCESS])
        ezsp.getTokenData = AsyncMock(
            return_value=GetTokenDataRsp(
                status=t.EmberStatus.SUCCESS,
                value=t.NV3StackTrustCenterToken(
                    mode=228,
                    eui64=t.EUI64.convert("BB:BB:BB:BB:BB:BB:BB:BB"),
                    key=t.KeyData.convert(
                        "21:8e:df:b8:50:a0:4a:b6:8b:c6:10:25:bc:4e:93:6a"
                    ),
                ).serialize(),
            )
        )

    if not has_library:
        ezsp.setTokenData = AsyncMock(return_value=[t.EmberStatus.LIBRARY_NOT_LOADED])
        ezsp.getTokenData = AsyncMock(
            return_value=GetTokenDataRsp(status=t.EmberStatus.LIBRARY_NOT_LOADED)
        )

    ezsp.getEui64 = ezsp_tclk_f.getEui64
    ezsp.getCurrentSecurityState = ezsp_tclk_f.getCurrentSecurityState

    ezsp.getEui64.return_value[0] = t.EUI64.convert("AA:AA:AA:AA:AA:AA:AA:AA")
    ezsp.getCurrentSecurityState.return_value[
        1
    ].trustCenterLongAddress = t.EUI64.convert("BB:BB:BB:BB:BB:BB:BB:BB")

    with caplog.at_level(logging.WARNING):
        assert (
            await repairs.fix_invalid_tclk_partner_ieee(ezsp) is fw_has_token_interface
        )

    assert "Fixing invalid TCLK" in caplog.text

    if fw_has_token_interface and has_library:
        assert "NV3 interface not available in this firmware" not in caplog.text

        assert ezsp.setTokenData.mock_calls == [
            call(
                token=t.NV3KeyId.NVM3KEY_STACK_TRUST_CENTER,
                index=0,
                token_data=t.NV3StackTrustCenterToken(
                    mode=228,
                    eui64=t.EUI64.convert("AA:AA:AA:AA:AA:AA:AA:AA"),
                    key=t.KeyData.convert(
                        "21:8e:df:b8:50:a0:4a:b6:8b:c6:10:25:bc:4e:93:6a"
                    ),
                ).serialize(),
            )
        ]
    else:
        assert "NV3 interface not available in this firmware" in caplog.text


def child_token(eui64: str, nwk: int) -> GetTokenDataRsp:
    return GetTokenDataRsp(
        status=t.EmberStatus.SUCCESS,
        value=t.NV3ChildTableEntry(
            eui64=t.EUI64.convert(eui64), id=t.NWK(nwk), flags=0x80
        ).serialize(),
    )


@pytest.mark.parametrize(
    ("tokens", "child_count", "reads", "removed"),
    [
        # No children, the table is not read
        (
            [
                child_token("00:11:22:33:44:55:66:00", 0x0000),
            ],
            0,
            0,
            [],
        ),
        # No duplicates, the scan stops after the last loaded entry
        (
            [
                child_token("00:11:22:33:44:55:66:00", 0x1000),
                child_token("00:11:22:33:44:55:66:01", 0x1001),
                child_token("00:00:00:00:00:00:00:00", 0x0000),
                child_token("00:00:00:00:00:00:00:00", 0x0000),
            ],
            2,
            2,
            [],
        ),
        # Erased and invalid entries keep their EUI64 but are not loaded by the stack
        (
            [
                child_token("00:11:22:33:44:55:66:00", 0x1000),
                child_token("00:11:22:33:44:55:66:00", 0x0000),
                child_token("00:11:22:33:44:55:66:00", 0xFFF8),
                child_token("00:11:22:33:44:55:66:00", 0xFFFF),
                child_token("00:11:22:33:44:55:66:01", 0x1001),
                child_token("00:00:00:00:00:00:00:00", 0x0000),
            ],
            2,
            5,
            [],
        ),
        # Duplicates count towards the child count, including one with a different
        # NWK address
        (
            [
                child_token("00:11:22:33:44:55:66:00", 0x1000),
                child_token("00:11:22:33:44:55:66:01", 0x1001),
                child_token("00:11:22:33:44:55:66:00", 0x1000),
                child_token("00:00:00:00:00:00:00:00", 0x0000),
                child_token("00:11:22:33:44:55:66:01", 0x2001),
                child_token("00:00:00:00:00:00:00:00", 0x0000),
            ],
            4,
            5,
            [2, 4],
        ),
        # The scan never reads past the end of the table
        (
            [
                child_token("00:11:22:33:44:55:66:00", 0x1000),
                child_token("00:11:22:33:44:55:66:00", 0x1000),
            ],
            3,
            2,
            [1],
        ),
    ],
)
async def test_fix_duplicate_children(
    ezsp_f: EZSP,
    tokens: list[GetTokenDataRsp],
    child_count: int,
    reads: int,
    removed: list[int],
    caplog,
) -> None:
    """Test that duplicate child table entries are erased."""
    ezsp_f.getParentChildParameters = AsyncMock(
        return_value=[child_count, t.EUI64.convert("ff:ff:ff:ff:ff:ff:ff:ff"), 0xFFFF]
    )
    ezsp_f.getConfigurationValue = AsyncMock(
        return_value=[t.EmberStatus.SUCCESS, len(tokens)]
    )
    ezsp_f.getTokenData = AsyncMock(side_effect=tokens)
    ezsp_f.setTokenData = AsyncMock(return_value=[t.EmberStatus.SUCCESS])

    with caplog.at_level(logging.WARNING):
        assert await repairs.fix_duplicate_children(ezsp_f) is bool(removed)

    assert ezsp_f.getParentChildParameters.mock_calls == [call()]

    if child_count == 0:
        assert len(ezsp_f.getConfigurationValue.mock_calls) == 0
    else:
        assert ezsp_f.getConfigurationValue.mock_calls == [
            call(configId=t.EzspConfigId.CONFIG_MAX_END_DEVICE_CHILDREN)
        ]

    assert ezsp_f.getTokenData.mock_calls == [
        call(token=t.NV3KeyId.NVM3KEY_STACK_CHILD_TABLE, index=index)
        for index in range(reads)
    ]

    expected_calls = []

    for index in removed:
        entry, _ = t.NV3ChildTableEntry.deserialize(tokens[index].value)
        expected_calls.append(
            call(
                token=t.NV3KeyId.NVM3KEY_STACK_CHILD_TABLE,
                index=index,
                token_data=entry.replace(id=t.NWK(0x0000)).serialize(),
            )
        )

    assert ezsp_f.setTokenData.mock_calls == expected_calls
    assert caplog.text.count("Removing duplicate child") == len(removed)


async def test_fix_duplicate_children_old_firmware(ezsp_f: EZSP, caplog) -> None:
    """Test that nothing is done when the firmware has no NV3 interface."""
    ezsp_f.getParentChildParameters = AsyncMock(
        return_value=[1, t.EUI64.convert("ff:ff:ff:ff:ff:ff:ff:ff"), 0xFFFF]
    )
    ezsp_f.getConfigurationValue = AsyncMock(return_value=[t.EmberStatus.SUCCESS, 32])
    ezsp_f.getTokenData = AsyncMock(side_effect=InvalidCommandError())
    ezsp_f.setTokenData = AsyncMock()

    with caplog.at_level(logging.DEBUG):
        assert await repairs.fix_duplicate_children(ezsp_f) is False

    assert "NV3 interface not available in this firmware" in caplog.text
    assert len(ezsp_f.getTokenData.mock_calls) == 1
    assert len(ezsp_f.setTokenData.mock_calls) == 0


async def test_update_tx_power(ezsp_f: EZSP, caplog) -> None:
    """Test update_tx_power behavior in various scenarios."""
    token_data = t.NV3StackNodeData(
        panId=t.EmberPanId(0x1234),
        radioTxPower=t.int8s(5),
        radioFreqChannel=t.uint8_t(15),
        stackProfile=t.uint8_t(0x02),
        nodeType=t.EmberNodeType.COORDINATOR,
        zigbeeNodeId=t.EmberNodeId(0x0000),
        extendedPanId=t.ExtendedPanId.convert("AA:BB:CC:DD:EE:FF:00:11"),
    )

    # Test 1: NV3 interface unavailable
    ezsp_f.getTokenData = AsyncMock(side_effect=InvalidCommandError())
    with caplog.at_level(logging.DEBUG):
        assert await repairs.update_tx_power(ezsp_f, tx_power=10) is False
    assert "NV3 interface not available in this firmware" in caplog.text

    # Test 2: TX power already correct (no write needed)
    ezsp_f.getTokenData = AsyncMock(
        return_value=GetTokenDataRsp(
            status=t.EmberStatus.SUCCESS,
            value=token_data.replace(radioTxPower=t.int8s(10)).serialize(),
        )
    )
    ezsp_f.setTokenData = AsyncMock()
    ezsp_f.getNetworkParameters = AsyncMock()
    assert await repairs.update_tx_power(ezsp_f, tx_power=10) is False
    assert len(ezsp_f.setTokenData.mock_calls) == 0
    assert len(ezsp_f.getNetworkParameters.mock_calls) == 0

    # Test 3: Successful TX power update
    ezsp_f.getTokenData = AsyncMock(
        return_value=GetTokenDataRsp(
            status=t.EmberStatus.SUCCESS,
            value=token_data.serialize(),
        )
    )
    ezsp_f.getNetworkParameters = AsyncMock(
        return_value=[
            t.EmberStatus.SUCCESS,
            t.EmberNodeType.COORDINATOR,
            t.EmberNetworkParameters(
                panId=t.EmberPanId(0x1234),
                extendedPanId=t.ExtendedPanId.convert("AA:BB:CC:DD:EE:FF:00:11"),
                radioChannel=t.uint8_t(15),
                radioTxPower=t.int8s(5),
                joinMethod=t.EmberJoinMethod.USE_MAC_ASSOCIATION,
                nwkManagerId=t.EmberNodeId(0x0000),
                nwkUpdateId=t.uint8_t(0),
                channels=t.Channels.ALL_CHANNELS,
            ),
        ]
    )
    ezsp_f.setTokenData = AsyncMock(return_value=[t.EmberStatus.SUCCESS])

    assert await repairs.update_tx_power(ezsp_f, tx_power=15) is True
    assert ezsp_f.setTokenData.mock_calls == [
        call(
            token=t.NV3KeyId.NVM3KEY_STACK_NODE_DATA,
            index=0,
            token_data=token_data.replace(radioTxPower=t.int8s(15)).serialize(),
        )
    ]
