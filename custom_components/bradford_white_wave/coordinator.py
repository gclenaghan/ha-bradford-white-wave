"""The data update coordinators for the Bradford White Wave integration."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from bradford_white_wave_client import (
    BradfordWhiteAuthError,
    BradfordWhiteClient,
    BradfordWhiteConnectError,
    BradfordWhiteMode,
    DeviceStatus,
    EnergyUsage,
    EnergyViewType,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    DOMAIN,
    ENERGY_USAGE_INTERVAL,
    FAST_INTERVAL,
    REGULAR_INTERVAL,
    TEMPERATURE_INTERVAL,
)
from .dev_client import DevBradfordWhiteClient

_LOGGER = logging.getLogger(__name__)

ENABLED_ENERGY_VIEWS: tuple[EnergyViewType, ...] = (
    EnergyViewType.WEEKLY,
    EnergyViewType.MONTHLY,
)


def _merge_device_metadata(summary: DeviceStatus, detailed: DeviceStatus) -> DeviceStatus:
    """Preserve list-only metadata (such as appliance_type) on detailed status objects."""
    return detailed.model_copy(
        update={
            "friendly_name": detailed.friendly_name or summary.friendly_name,
            "serial_number": detailed.serial_number or summary.serial_number,
            "appliance_type": detailed.appliance_type or summary.appliance_type,
            "access_level": (
                detailed.access_level if detailed.access_level is not None else summary.access_level
            ),
        }
    )


class BradfordWhiteWaveStatusCoordinator(DataUpdateCoordinator[dict[str, DeviceStatus]]):
    """Coordinator for device status, updating with a frequent interval."""

    def __init__(
        self, hass: HomeAssistant, client: BradfordWhiteClient, entry: ConfigEntry
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_status",
            update_interval=REGULAR_INTERVAL,
        )
        self.client = client
        self.entry = entry
        self._last_control_monotonic: float | None = None
        self._devices_cache: list[DeviceStatus] = []

    def _is_fast_poll_active(self) -> bool:
        """Return True if within the fast-polling window following a control action."""
        if self._last_control_monotonic is None:
            return False
        return (time.monotonic() - self._last_control_monotonic) < REGULAR_INTERVAL.total_seconds()

    @callback
    def mark_control_action(self) -> None:
        """Record a control write and switch to the fast polling interval."""
        self._last_control_monotonic = time.monotonic()
        if self.update_interval != FAST_INTERVAL:
            _LOGGER.debug("Setting fast update interval")
            self.update_interval = FAST_INTERVAL

    @callback
    def apply_optimistic_temperature(self, mac_address: str, temperature: int) -> None:
        """Update cached device setpoint optimistically and schedule fast polling."""
        self.mark_control_action()
        if self.data and (current := self.data.get(mac_address)) is not None:
            updated = current.model_copy(update={"setpoint_fahrenheit": temperature})
            self.async_set_updated_data({**self.data, mac_address: updated})

    @callback
    def apply_optimistic_mode(self, mac_address: str, mode: BradfordWhiteMode) -> None:
        """Update cached device mode optimistically and schedule fast polling."""
        self.mark_control_action()
        if self.data and (current := self.data.get(mac_address)) is not None:
            updated = current.model_copy(update={"heat_mode_value": int(mode)})
            self.async_set_updated_data({**self.data, mac_address: updated})

    async def _async_update_data(self) -> dict[str, DeviceStatus]:
        """Fetch latest data from the device status endpoint."""
        try:
            fast_poll = self._is_fast_poll_active()
            if fast_poll:
                if self.update_interval != FAST_INTERVAL:
                    _LOGGER.debug("Setting fast update interval")
                    self.update_interval = FAST_INTERVAL
            elif (
                self._last_control_monotonic is not None or self.update_interval != REGULAR_INTERVAL
            ):
                _LOGGER.debug("Setting regular update interval")
                self.update_interval = REGULAR_INTERVAL
                self._last_control_monotonic = None

            if fast_poll and self._devices_cache:
                devices = self._devices_cache
            else:
                devices = await self.client.list_devices()
                self._devices_cache = devices

            device_map: dict[str, DeviceStatus] = {}
            for device in devices:
                detailed_device = await self.client.get_status(device.mac_address)
                merged = _merge_device_metadata(device, detailed_device)
                device_map[merged.mac_address] = merged

            return device_map

        except BradfordWhiteAuthError as err:
            raise ConfigEntryAuthFailed(
                f"Authentication failed while updating status: {err}"
            ) from err
        except BradfordWhiteConnectError as err:
            raise UpdateFailed(f"Error communicating with API: {err}") from err
        except Exception as err:
            raise UpdateFailed(f"Unexpected error: {err}") from err


class BradfordWhiteWaveEnergyCoordinator(
    DataUpdateCoordinator[dict[str, dict[str, list[EnergyUsage]]]]
):
    """Coordinator for energy usage data."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: BradfordWhiteClient,
        entry: ConfigEntry,
        status_coordinator: BradfordWhiteWaveStatusCoordinator | None = None,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_energy",
            update_interval=ENERGY_USAGE_INTERVAL,
        )
        self.client = client
        self.entry = entry
        self.status_coordinator = status_coordinator

    async def _async_update_data(self) -> dict[str, dict[str, list[EnergyUsage]]]:
        """Fetch latest energy data."""
        data: dict[str, dict[str, list[EnergyUsage]]] = {}

        try:
            if self.status_coordinator and self.status_coordinator.data:
                devices = list(self.status_coordinator.data.values())
            else:
                devices = await self.client.list_devices()

            for device in devices:
                device_data: dict[str, list[EnergyUsage]] = {}
                for view_type in ENABLED_ENERGY_VIEWS:
                    usage = await self.client.get_energy_usage(device.mac_address, view_type)
                    device_data[view_type.value] = usage

                data[device.mac_address] = device_data

        except BradfordWhiteAuthError as err:
            raise ConfigEntryAuthFailed(
                f"Authentication failed while updating energy usage: {err}"
            ) from err
        except BradfordWhiteConnectError as err:
            raise UpdateFailed(f"Error communicating with API: {err}") from err
        except Exception as err:
            raise UpdateFailed(f"Unexpected error: {err}") from err

        return data


class BradfordWhiteWaveTemperatureCoordinator(DataUpdateCoordinator[dict[str, dict[str, float]]]):
    """Coordinator for temperature probe readings (development server only)."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: DevBradfordWhiteClient,
        entry: ConfigEntry,
        status_coordinator: BradfordWhiteWaveStatusCoordinator,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_temperature",
            update_interval=TEMPERATURE_INTERVAL,
        )
        self.client = client
        self.status_coordinator = status_coordinator
        # Last attempt per heater: (monotonic time, readings or None if it failed). Kept in
        # hass.data so that reloading the integration doesn't cause an early read.
        self._last_reads: dict[str, tuple[float, dict[str, float] | None]] = hass.data.setdefault(
            f"{DOMAIN}_temperature_reads", {}
        )

    async def _async_update_data(self) -> dict[str, dict[str, float]]:
        """Read each heater at most once per interval, leaving out any that don't answer."""
        data: dict[str, dict[str, float]] = {}
        macs = list(self.status_coordinator.data or {})

        for mac_address in macs:
            now = time.monotonic()
            last_read = self._last_reads.get(mac_address)
            if last_read and now - last_read[0] < TEMPERATURE_INTERVAL.total_seconds():
                if last_read[1] is not None:
                    data[mac_address] = last_read[1]
                continue

            readings: dict[str, float] | None = None
            try:
                readings = await self.client.get_appliance_sensors(mac_address)
            except BradfordWhiteAuthError as err:
                raise ConfigEntryAuthFailed(
                    f"Authentication failed while updating temperatures: {err}"
                ) from err
            except BradfordWhiteConnectError as err:
                _LOGGER.debug("No temperature readings from a water heater: %s", err)
            else:
                data[mac_address] = readings
            self._last_reads[mac_address] = (now, readings)

        if macs and not data:
            raise UpdateFailed("No water heater returned temperature readings")
        return data


@dataclass
class BradfordWhiteWaveData:
    """Runtime data for the Bradford White Wave integration."""

    client: BradfordWhiteClient
    status_coordinator: BradfordWhiteWaveStatusCoordinator
    energy_coordinator: BradfordWhiteWaveEnergyCoordinator
    temperature_coordinator: BradfordWhiteWaveTemperatureCoordinator | None = None


type BradfordWhiteConfigEntry = ConfigEntry[BradfordWhiteWaveData]
