"""Shared entity bases."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .alerts import TripTracker
from .const import DOMAIN
from .coordinator import BusMonitorCoordinator


class ProfileEntity(CoordinatorEntity[BusMonitorCoordinator]):
    """An entity for one bus profile (bus + stop + time window).

    Each profile is a config subentry and gets its own device (a device belongs to one
    subentry); the bus's map tracker lives there too, so nothing sits outside a profile.
    Entity unique_ids don't depend on the device, so entity IDs from before profiles were
    subentries are kept.
    """

    _attr_has_entity_name = True

    def __init__(self, coordinator: BusMonitorCoordinator, tracker: TripTracker, key: str) -> None:
        super().__init__(coordinator)
        self._tracker = tracker
        cfg = tracker.config
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{cfg.profile_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"profile_{cfg.profile_id}")},
            name=cfg.name,
            model="Bus profile",
            manufacturer="Bus Monitor",
        )
