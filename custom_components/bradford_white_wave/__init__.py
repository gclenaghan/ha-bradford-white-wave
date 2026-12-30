"""The Bradford White Wave integration."""

from __future__ import annotations

import logging

from bradford_white_wave_client import (
    BradfordWhiteAuthError,
    BradfordWhiteClient,
    BradfordWhiteConnectError,
)
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import CONF_REFRESH_TOKEN, CONF_USE_DEV_SERVER
from .coordinator import (
    BradfordWhiteConfigEntry,
    BradfordWhiteWaveData,
    BradfordWhiteWaveEnergyCoordinator,
    BradfordWhiteWaveStatusCoordinator,
    BradfordWhiteWaveTemperatureCoordinator,
)
from .dev_client import DevBradfordWhiteClient

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.WATER_HEATER]


async def async_setup_entry(hass: HomeAssistant, entry: BradfordWhiteConfigEntry) -> bool:
    """Set up Bradford White Wave from a config entry."""
    refresh_token = entry.data.get(CONF_REFRESH_TOKEN)
    email = entry.data.get(CONF_EMAIL)
    password = entry.data.get(CONF_PASSWORD)

    @callback
    def _async_persist_refresh_token(new_refresh_token: str) -> None:
        """Persist rotated refresh tokens to the config entry."""
        if entry.data.get(CONF_REFRESH_TOKEN) != new_refresh_token:
            _LOGGER.debug("Persisting updated refresh token to config entry")
            hass.config_entries.async_update_entry(
                entry,
                data={**entry.data, CONF_REFRESH_TOKEN: new_refresh_token},
            )

    use_dev_server = entry.data.get(CONF_USE_DEV_SERVER, False)
    client_cls = DevBradfordWhiteClient if use_dev_server else BradfordWhiteClient
    client = client_cls(
        refresh_token=refresh_token,
        email=email,
        password=password,
        session=async_get_clientsession(hass),
        on_token_update=_async_persist_refresh_token,
    )
    try:
        await client.authenticate()
    except BradfordWhiteAuthError as ex:
        await client.close()
        raise ConfigEntryAuthFailed(f"Authentication failed with Bradford White Wave: {ex}") from ex
    except BradfordWhiteConnectError as ex:
        await client.close()
        raise ConfigEntryNotReady(f"Failed to connect to Bradford White Wave: {ex}") from ex
    except Exception as ex:
        await client.close()
        _LOGGER.exception("Unexpected error authenticating with Bradford White Wave")
        raise ConfigEntryNotReady(
            f"Unexpected error connecting to Bradford White Wave: {ex}"
        ) from ex

    status_coordinator = BradfordWhiteWaveStatusCoordinator(hass, client, entry)
    await status_coordinator.async_config_entry_first_refresh()

    energy_coordinator = BradfordWhiteWaveEnergyCoordinator(hass, client, entry, status_coordinator)
    await energy_coordinator.async_config_entry_first_refresh()

    temperature_coordinator = None
    if isinstance(client, DevBradfordWhiteClient):
        temperature_coordinator = BradfordWhiteWaveTemperatureCoordinator(
            hass, client, entry, status_coordinator
        )
        # Not a first refresh: an offline heater must not block the rest of the integration.
        await temperature_coordinator.async_refresh()

    entry.runtime_data = BradfordWhiteWaveData(
        client, status_coordinator, energy_coordinator, temperature_coordinator
    )

    # Clean up deprecated operation_mode select entities from 1.x installs
    ent_reg = er.async_get(hass)
    for entity_entry in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        if entity_entry.domain == Platform.SELECT:
            ent_reg.async_remove(entity_entry.entity_id)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: BradfordWhiteConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        await entry.runtime_data.client.close()

    return unload_ok
