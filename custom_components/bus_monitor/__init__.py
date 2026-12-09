"""Bus Monitor: school-bus arrival alerts from a Traccar server, a Bouncie account or any
GPS tracker already in Home Assistant."""

from __future__ import annotations

from datetime import datetime, timedelta

import aiohttp
import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    ServiceValidationError,
)
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_create_clientsession, async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .calibration import checkpoint_stats, suggest_checkpoints
from .const import (
    CONF_BASE_URL,
    CONF_DEVICES,
    CONF_PASSWORD,
    CONF_PROVIDER,
    CONF_USERNAME,
    DOMAIN,
    OPT_PROFILES,
    PROVIDER_BOUNCIE,
    PROVIDER_HA_TRACKER,
    PROVIDER_TRACCAR,
    SERVICE_DESCRIBE,
    SERVICE_RESET_TRIP,
    SERVICE_SUGGEST,
    STREETS_STORAGE_KEY,
    STREETS_STORAGE_VERSION,
)
from .coordinator import BusMonitorCoordinator
from .geocoder import OverpassGeocoder
from .locator import async_describe
from .models import BusConfig, default_season_end
from .panel import async_setup_frontend, async_update_panel
from .profiles import entry_profiles, new_profile_subentry
from .providers import CannotConnect, InvalidAuth, Provider
from .providers.bouncie import BouncieClient
from .providers.ha_tracker import HomeAssistantTrackers
from .providers.traccar import TraccarClient
from .websocket import async_register_websocket

PLATFORMS = [Platform.DEVICE_TRACKER, Platform.SENSOR, Platform.BINARY_SENSOR]

type BusMonitorConfigEntry = ConfigEntry[BusMonitorCoordinator]

RESET_SCHEMA = vol.Schema({vol.Optional("profile"): cv.string})
SUGGEST_SCHEMA = vol.Schema(
    {
        vol.Optional("profile"): cv.string,
        vol.Optional("minutes", default=[10, 5, 2]): vol.All(cv.ensure_list, [vol.Coerce(int)]),
    }
)
DESCRIBE_SCHEMA = vol.Schema(
    {
        vol.Optional("profile"): cv.string,
        vol.Optional("tts_entity"): cv.entity_id,
        vol.Optional("media_player_entity"): cv.entity_ids,
    }
)


async def _async_provider(hass: HomeAssistant, entry: BusMonitorConfigEntry) -> Provider:
    if entry.data[CONF_PROVIDER] == PROVIDER_HA_TRACKER:
        return HomeAssistantTrackers(hass)
    if entry.data[CONF_PROVIDER] == PROVIDER_BOUNCIE:
        implementation = await config_entry_oauth2_flow.async_get_config_entry_implementation(
            hass, entry
        )
        oauth = config_entry_oauth2_flow.OAuth2Session(hass, entry, implementation)
        return BouncieClient(async_get_clientsession(hass), oauth)
    # Dedicated session: Traccar uses a session cookie that must not leak into
    # Home Assistant's shared aiohttp session.
    session = async_create_clientsession(hass, cookie_jar=aiohttp.CookieJar(unsafe=True))
    return TraccarClient(
        session,
        entry.data[CONF_BASE_URL],
        entry.data[CONF_USERNAME],
        entry.data[CONF_PASSWORD],
    )


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """v1 (Traccar only, int device ids) -> v2 (provider key, str device ids);
    2.1 -> 2.2 (every profile gets a school-year end, so it pauses for the summer);
    2.2 -> 2.3 (profiles move from the options to subentries)."""
    if entry.version > 2:
        return False
    if entry.version == 1:
        data = {
            **entry.data,
            CONF_PROVIDER: PROVIDER_TRACCAR,
            CONF_DEVICES: [str(i) for i in entry.data.get(CONF_DEVICES, [])],
        }
        profiles = {
            pid: {**p, "device_id": str(p["device_id"])}
            for pid, p in (entry.options.get(OPT_PROFILES) or {}).items()
        }
        options = {**entry.options, OPT_PROFILES: profiles} if profiles else dict(entry.options)
        hass.config_entries.async_update_entry(
            entry, data=data, options=options, version=2, minor_version=1
        )
    if entry.minor_version < 2:
        end = default_season_end(dt_util.now().date()).isoformat()
        profiles = {
            pid: {**p, "season_end": p.get("season_end") or end}
            for pid, p in (entry.options.get(OPT_PROFILES) or {}).items()
        }
        options = {**entry.options, OPT_PROFILES: profiles} if profiles else dict(entry.options)
        hass.config_entries.async_update_entry(entry, options=options, minor_version=2)
    if entry.minor_version < 3:
        # Each profile becomes its own subentry: listed under the provider, with its own
        # Reconfigure and Delete. Ids (and so entities, trips and scripts) are unchanged.
        for pid, settings in (entry.options.get(OPT_PROFILES) or {}).items():
            hass.config_entries.async_add_subentry(entry, new_profile_subentry(pid, settings))
        options = {k: v for k, v in entry.options.items() if k != OPT_PROFILES}
        hass.config_entries.async_update_entry(entry, options=options, minor_version=3)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: BusMonitorConfigEntry) -> bool:
    client = await _async_provider(hass, entry)
    try:
        await client.login()
        devices = {d.id: d for d in await client.devices()}
    except InvalidAuth as err:
        raise ConfigEntryAuthFailed from err
    except CannotConnect as err:
        raise ConfigEntryNotReady(str(err)) from err

    # The buses picked at setup, plus any other vehicle on the account that a profile was
    # switched to later (e.g. the school assigned a new bus for the school year).
    device_ids = [str(i) for i in entry.data[CONF_DEVICES]]
    for profile in entry_profiles(entry).values():
        if (device_id := str(profile["device_id"])) not in device_ids:
            device_ids.append(device_id)
    coordinator = BusMonitorCoordinator(hass, entry, client, device_ids, devices)
    coordinator.geocoder = await _async_geocoder(hass)
    await coordinator.async_load()
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    _remove_bus_devices(hass, entry)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    async_register_websocket(hass)
    await async_setup_frontend(hass)
    await async_update_panel(hass, setting_up=entry)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    _register_services(hass)
    return True


def _remove_bus_devices(hass: HomeAssistant, entry: BusMonitorConfigEntry) -> None:
    """Remove the per-bus devices and trackers from before v0.8.3.

    Each profile now has its own bus tracker, so a bus no longer needs a device outside
    the profiles (Home Assistant listed it under "Devices that don't belong to a sub-entry").
    """
    dev_reg = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        ours = [i for d, i in device.identifiers if d == DOMAIN]
        if ours and not any(i.startswith("profile_") for i in ours):
            dev_reg.async_remove_device(device.id)
    ent_reg = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        if entity.domain == "device_tracker" and entity.unique_id.endswith("_tracker"):
            ent_reg.async_remove(entity.entity_id)


async def _async_geocoder(hass: HomeAssistant) -> OverpassGeocoder:
    """One shared street lookup with a cache that survives restarts."""
    data = hass.data.setdefault(DOMAIN, {})
    if (geocoder := data.get("geocoder")) is None:
        store: Store = Store(hass, STREETS_STORAGE_VERSION, STREETS_STORAGE_KEY)
        cache = await store.async_load()

        def _schedule_save() -> None:
            store.async_delay_save(lambda: geocoder.cache, 30)

        geocoder = OverpassGeocoder(async_get_clientsession(hass), cache=cache, on_change=_schedule_save)
        data["geocoder"] = geocoder
    return geocoder


async def async_unload_entry(hass: HomeAssistant, entry: BusMonitorConfigEntry) -> bool:
    if unloaded := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        await async_update_panel(hass, unloading=entry)
        await entry.runtime_data.store.async_save(entry.runtime_data.data_to_save())
    return unloaded


async def _async_reload(hass: HomeAssistant, entry: BusMonitorConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


RECENT_WINDOW_S = 30 * 60  # a run that ended this recently still counts as the current one


def _window_rank(cfg: BusConfig, now: datetime) -> float:
    """Seconds until the profile's run is the relevant one: 0 while it runs or just ended,
    otherwise the time until its next watch window starts on one of its school days.
    Days after the profile's season end don't count."""
    best = float("inf")
    for offset in range(8):
        day = now.date() + timedelta(days=offset)
        if cfg.season_end is not None and day > cfg.season_end:
            break  # the school year has ended: the profile is paused
        if day.weekday() not in cfg.weekdays:
            continue
        start = datetime.combine(day, cfg.active_start, tzinfo=now.tzinfo)
        end = datetime.combine(day, cfg.active_end, tzinfo=now.tzinfo)
        if now <= end + timedelta(seconds=RECENT_WINDOW_S):
            best = max((start - now).total_seconds(), 0)
            break
    return best


def _find(hass: HomeAssistant, profile: str | None) -> tuple[BusMonitorCoordinator, str]:
    """Find a profile by its id or its name.

    With no profile given, use the run that is on now (or just ended), else the next one.
    """
    found = [
        (entry.runtime_data, pid, tracker.config.name)
        for entry in hass.config_entries.async_loaded_entries(DOMAIN)
        for pid, tracker in entry.runtime_data.trackers.items()
    ]
    if not profile or not profile.strip():
        if not found:
            raise ServiceValidationError("No bus profiles are set up yet")
        now = dt_util.now()
        coord, pid, _ = min(found, key=lambda f: _window_rank(f[0].trackers[f[1]].config, now))
        return coord, pid
    wanted = profile.strip()
    for coord, pid, _ in found:
        if pid == wanted:
            return coord, pid
    for key in (wanted.casefold(), slugify(wanted)):
        for coord, pid, name in found:
            if key in (name.casefold(), slugify(name), pid.casefold()):
                return coord, pid
    names = ", ".join(sorted(name for _, _, name in found)) or "none"
    raise ServiceValidationError(f"Unknown bus profile '{profile}'. Profiles: {names}")


def _register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_RESET_TRIP):
        return

    async def reset_trip(call: ServiceCall) -> None:
        coord, profile = _find(hass, call.data.get("profile"))
        coord.reset_trip(profile)

    async def suggest(call: ServiceCall) -> dict:
        coord, profile = _find(hass, call.data.get("profile"))
        trips = coord.recorder.trips_for(profile)
        cfg = coord.trackers[profile].config
        return {
            "trips_recorded": len(trips),
            "suggestions": suggest_checkpoints(trips, call.data["minutes"]),
            "current_checkpoints": [
                {**c.as_dict(), "actual_minutes_to_stop": checkpoint_stats(trips, c.label)}
                for c in cfg.checkpoints
            ],
        }

    async def describe(call: ServiceCall) -> dict:
        coord, profile = _find(hass, call.data.get("profile"))
        result = await async_describe(hass, coord, profile)
        if call.data.get("tts_entity") and call.data.get("media_player_entity"):
            await hass.services.async_call(
                "tts",
                "speak",
                {
                    "entity_id": call.data["tts_entity"],
                    "media_player_entity_id": call.data["media_player_entity"],
                    "message": result["text"],
                },
                blocking=True,
                context=call.context,
            )
        return result

    hass.services.async_register(
        DOMAIN,
        SERVICE_DESCRIBE,
        describe,
        schema=DESCRIBE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(DOMAIN, SERVICE_RESET_TRIP, reset_trip, schema=RESET_SCHEMA)
    hass.services.async_register(
        DOMAIN,
        SERVICE_SUGGEST,
        suggest,
        schema=SUGGEST_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
