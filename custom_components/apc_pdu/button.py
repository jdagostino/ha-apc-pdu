"""Provide outlet power cycling and confirmation buttons."""
from __future__ import annotations

from collections.abc import Iterable

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import APCPDUCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: APCPDUCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(_outlet_buttons(coordinator))


def _outlet_buttons(coordinator: APCPDUCoordinator) -> Iterable[ButtonEntity]:
    for outlet in range(1, coordinator.outlet_count + 1):
        yield APCPDURebootButton(coordinator, outlet)
        if outlet in coordinator.protected_outlets:
            yield APCPDUArmButton(coordinator, outlet)


class _OutletButton(CoordinatorEntity[APCPDUCoordinator], ButtonEntity):
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: APCPDUCoordinator, outlet: int, action: str) -> None:
        super().__init__(coordinator)
        self._outlet = outlet
        label = coordinator.outlet_names.get(outlet, "").strip() or f"Outlet {outlet}"
        self._attr_name = f"{action.title()} {label}"
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{action}_{outlet}"

    @property
    def device_info(self) -> DeviceInfo:
        return self.coordinator.device_info


class APCPDURebootButton(_OutletButton):
    _attr_device_class = ButtonDeviceClass.RESTART

    def __init__(self, coordinator: APCPDUCoordinator, outlet: int) -> None:
        super().__init__(coordinator, outlet, "reboot")

    async def async_press(self) -> None:
        await self.coordinator.async_reboot_outlet(self._outlet)


class APCPDUArmButton(_OutletButton):
    _attr_icon = "mdi:shield-key-outline"

    def __init__(self, coordinator: APCPDUCoordinator, outlet: int) -> None:
        super().__init__(coordinator, outlet, "arm")

    async def async_press(self) -> None:
        self.coordinator.arm_outlet(self._outlet)
