"""Button platform for the NASA AERONET integration."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_SITE, DOMAIN
from .coordinators import AeronetDataCoordinator

REFRESH_BUTTON = ButtonEntityDescription(
    key="refresh",
    translation_key="refresh",
    icon="mdi:refresh",
    entity_category=EntityCategory.DIAGNOSTIC,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the manual refresh button for an AERONET config entry."""
    store = hass.data[DOMAIN][entry.entry_id]
    coord: AeronetDataCoordinator = store["data"]
    async_add_entities([AeronetRefreshButton(coord, entry)])


class AeronetRefreshButton(CoordinatorEntity, ButtonEntity):
    """Trigger an immediate NASA AERONET poll (bypasses backoff delay)."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: AeronetDataCoordinator,
        entry: ConfigEntry,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = REFRESH_BUTTON
        self._coord = coordinator
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_{REFRESH_BUTTON.key}"

    @property
    def unique_id(self) -> str:
        return self._attr_unique_id

    @property
    def available(self) -> bool:
        """Keep the manual refresh button pressable even during outages/backoff."""
        return True

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            entry_type=DeviceEntryType.SERVICE,
            identifiers={(DOMAIN, self._entry.entry_id)},
            name=f"AERONET · {self._entry.data.get(CONF_SITE, '')}",
            manufacturer="NASA AERONET",
            configuration_url="https://aeronet.gsfc.nasa.gov/",
        )

    async def async_press(self) -> None:
        """Fetch fresh AERONET data immediately."""
        await self._coord.async_refresh()
