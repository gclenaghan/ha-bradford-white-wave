"""Tests for the development server's temperature probe sensors."""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bradford_white_wave_client import (
    BradfordWhiteAuthError,
    BradfordWhiteClient,
    BradfordWhiteConnectError,
    DeviceStatus,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.bradford_white_wave import async_setup_entry
from custom_components.bradford_white_wave.coordinator import (
    BradfordWhiteWaveTemperatureCoordinator,
)
from custom_components.bradford_white_wave.dev_client import DevBradfordWhiteClient
from custom_components.bradford_white_wave.sensor import (
    BradfordWhiteWaveTemperatureSensor,
)
from custom_components.bradford_white_wave.sensor import (
    async_setup_entry as async_setup_sensors,
)

PKG = "custom_components.bradford_white_wave"
MAC = "AA:BB:CC:DD:EE:FF"
OFFLINE = BradfordWhiteConnectError("API request failed: 408")
MINUTE = 60


@pytest.fixture
def clock() -> Iterator[MagicMock]:
    """Control the coordinators' clock."""
    with patch(f"{PKG}.coordinator.time.monotonic", return_value=1000.0) as monotonic:
        yield monotonic


async def test_heater_is_read_at_most_every_5_minutes(clock: MagicMock) -> None:
    """Manual refreshes, reloads and failures never cause an early read."""
    hass = MagicMock(data={})
    client = MagicMock(get_appliance_sensors=AsyncMock(return_value={"t1": 120.0}))
    status = MagicMock(data={MAC: None})

    def create() -> BradfordWhiteWaveTemperatureCoordinator:
        return BradfordWhiteWaveTemperatureCoordinator(hass, client, ConfigEntry(), status)

    coordinator = create()
    assert coordinator.update_interval.total_seconds() == 5 * MINUTE
    read = client.get_appliance_sensors

    assert await coordinator._async_update_data() == {MAC: {"t1": 120.0}}
    clock.return_value += 5 * MINUTE - 1
    assert await coordinator._async_update_data() == {MAC: {"t1": 120.0}}
    assert await create()._async_update_data() == {MAC: {"t1": 120.0}}
    assert read.await_count == 1

    clock.return_value += 1
    read.side_effect = OFFLINE
    for _ in range(2):
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()
    assert read.await_count == 2

    clock.return_value += 5 * MINUTE
    read.side_effect = None
    assert await coordinator._async_update_data() == {MAC: {"t1": 120.0}}
    assert read.await_count == 3


async def test_client_parses_probe_readings() -> None:
    """Probe names are case-insensitive; unknown and unreadable values are skipped."""
    client = DevBradfordWhiteClient(session=MagicMock())
    response = {
        "T1": {"value": 118.5, "sensor_details": {"unit": "°"}},
        "t3a": {"value": "61", "sensor_details": {"unit": "°"}},
        "T5": {"value": None, "sensor_details": {"unit": "°"}},
        "Fan": 1,
    }
    with patch.object(client, "_request", AsyncMock(return_value=response)) as request:
        assert await client.get_appliance_sensors(MAC) == {"t1": 118.5, "t3a": 61.0}
    request.assert_awaited_once_with(
        "GET", "/wave/getApplianceSensors", params={"mac_address": MAC}
    )

    with (
        patch.object(client, "_request", AsyncMock(return_value=[])),
        pytest.raises(BradfordWhiteConnectError),
    ):
        await client.get_appliance_sensors(MAC)


async def test_coordinator_tolerates_one_offline_heater(clock: MagicMock) -> None:
    """One silent heater is left out; all silent fails the update; auth errors reauthenticate."""
    client = MagicMock()
    status = MagicMock(data={"one": None, "two": None})
    coordinator = BradfordWhiteWaveTemperatureCoordinator(
        MagicMock(data={}), client, ConfigEntry(), status
    )

    client.get_appliance_sensors = AsyncMock(side_effect=[OFFLINE, {"t1": 120.0}])
    assert await coordinator._async_update_data() == {"two": {"t1": 120.0}}

    clock.return_value += 5 * MINUTE
    client.get_appliance_sensors = AsyncMock(side_effect=OFFLINE)
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    clock.return_value += 5 * MINUTE
    client.get_appliance_sensors = AsyncMock(side_effect=BradfordWhiteAuthError("no"))
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


async def _set_up(client_cls: type, device: DeviceStatus) -> tuple[ConfigEntry, MagicMock, list]:
    hass = MagicMock(data={})
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    is_dev = client_cls is DevBradfordWhiteClient
    entry = ConfigEntry(data={"use_dev_server": is_dev})
    client = MagicMock(spec=client_cls)
    client.list_devices.return_value = [device]
    client.get_status.return_value = device
    client.get_energy_usage.return_value = []
    if is_dev:
        client.get_appliance_sensors.side_effect = OFFLINE

    with patch.object(client_cls, "__new__", return_value=client):
        await async_setup_entry(hass, entry)
    added: list = []
    await async_setup_sensors(hass, entry, added.extend)
    return entry, client, [added]


async def test_heater_offline_at_startup_gets_sensors_later(
    sample_summary_device: DeviceStatus, clock: MagicMock
) -> None:
    """Setup succeeds with the heater offline, and probes appear once, when it answers."""
    entry, client, (added,) = await _set_up(DevBradfordWhiteClient, sample_summary_device)
    assert len(added) == 6  # energy only

    client.get_appliance_sensors.side_effect = None
    client.get_appliance_sensors.return_value = {"t1": 118.5, "t2": 121.0}
    clock.return_value += 5 * MINUTE
    coordinator = entry.runtime_data.temperature_coordinator
    await coordinator.async_refresh()
    await coordinator.async_refresh()

    probes = [e for e in added if isinstance(e, BradfordWhiteWaveTemperatureSensor)]
    assert [(p._attr_translation_key, p.native_value) for p in probes] == [
        ("t1_temperature", 118.5),
        ("t2_temperature", 121.0),
    ]
    assert probes[0]._attr_unique_id == f"{MAC}_t1_temperature"
    assert probes[0].available

    clock.return_value += 5 * MINUTE
    client.get_appliance_sensors.return_value = {"t2": 121.0}
    await coordinator.async_refresh()
    assert not probes[0].available
    assert probes[1].available


async def test_production_has_no_temperature_sensors(sample_summary_device: DeviceStatus) -> None:
    """The endpoint doesn't exist on production, so it is never polled there."""
    entry, _, (added,) = await _set_up(BradfordWhiteClient, sample_summary_device)
    assert entry.runtime_data.temperature_coordinator is None
    assert len(added) == 6
