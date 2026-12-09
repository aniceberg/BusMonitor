"""Live bus location, one tracker per profile."""

from __future__ import annotations

from homeassistant.components.device_tracker import SourceType, TrackerEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import BusMonitorConfigEntry
from .entity import ProfileEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: BusMonitorConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    for pid, tracker in coordinator.trackers.items():
        async_add_entities(
            [BusTracker(coordinator, tracker)], config_subentry_id=coordinator.subentry_ids[pid]
        )


class BusTracker(ProfileEntity, TrackerEntity):
    """Where the profile's bus is. Lives on the profile's device, so the bus has no
    device of its own outside the profiles (two profiles on one bus get one each)."""

    _attr_source_type = SourceType.GPS

    def __init__(self, coordinator, tracker) -> None:
        super().__init__(coordinator, tracker, "bus")
        self._attr_name = "Bus"

    @property
    def _position(self):
        return (self.coordinator.data or {}).get(self._tracker.config.device_id)

    @property
    def available(self) -> bool:
        return super().available and self._position is not None

    @property
    def latitude(self) -> float | None:
        pos = self._position
        return pos.lat if pos else None

    @property
    def longitude(self) -> float | None:
        pos = self._position
        return pos.lon if pos else None

    @property
    def extra_state_attributes(self) -> dict:
        pos = self._position
        if not pos:
            return {}
        return {
            "speed_mph": round(pos.speed_mps * 2.23694, 1),
            "course": pos.course,
            "last_fix": pos.fix_time.isoformat(),
        }
