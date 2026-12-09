"""Home Assistant level tests with a mocked Traccar client (Bouncie: tests/test_bouncie_ha.py)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState, FlowType
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.bus_monitor.const import DOMAIN, EVENT_ALERT
from custom_components.bus_monitor.models import Position
from custom_components.bus_monitor.profiles import entry_profiles, profile_subentries
from custom_components.bus_monitor.providers import CannotConnect, Device, InvalidAuth
from custom_components.bus_monitor.providers.traccar import NotTraccar

CONN = {"base_url": "http://gps.example:8082", "username": "u", "password": "p"}
DATA = {**CONN, "provider": "traccar", "devices": ["1"]}
DEVICES = [Device("1", "Bus 12", "b12"), Device("2", "Bus 34", "b34")]


NEW_PROFILE = {
    "name": "Morning",
    "device": "2",
    "location": {"latitude": 40.0, "longitude": -75.0, "radius": 75},
    "late_grace_min": 10,
    "active_start": "05:30:00",
    "active_end": "09:30:00",
    "weekdays": ["0", "1", "2", "3", "4"],
    "offline_after_min": 0,
    "season_end": "2099-06-30",
}


def suggested(form, field):
    """The value a form prefills for one field."""
    for key in form["data_schema"].schema:
        if key == field:
            return (key.description or {}).get("suggested_value")
    raise KeyError(field)


def _client(positions=None, login_exc=None):
    client = AsyncMock()
    client.name = client.manufacturer = "Traccar"
    client.login = AsyncMock(side_effect=login_exc)
    client.devices = AsyncMock(return_value=DEVICES)
    client.positions = AsyncMock(return_value=positions or [])
    return client


async def _traccar_form(hass):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.MENU
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "traccar"}
    )


async def test_config_flow_happy_path_leads_into_the_first_profile(hass: HomeAssistant):
    client = _client()
    with (
        patch("custom_components.bus_monitor.config_flow.TraccarClient", return_value=client),
        patch("custom_components.bus_monitor.TraccarClient", return_value=client),
    ):
        result = await _traccar_form(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CONN)
        assert result["step_id"] == "devices"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"devices": ["2"]})
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {**DATA, "devices": ["2"]}

    # The app opens this flow next: the profile form, with the picked bus preselected.
    flow_type, flow_id = result["next_flow"]
    assert flow_type == FlowType.CONFIG_SUBENTRIES_FLOW
    form = hass.config_entries.subentries.async_get(flow_id)
    assert form["step_id"] == "user"
    entry = result["result"]
    assert form["handler"] == (entry.entry_id, "bus_profile")
    shown = await hass.config_entries.subentries.async_configure(flow_id)
    assert suggested(shown, "device") == "2"
    assert suggested(shown, "name") == "Morning"
    assert suggested(shown, "location") == {
        "latitude": hass.config.latitude,
        "longitude": hass.config.longitude,
        "radius": 75,
    }

    with patch("custom_components.bus_monitor.TraccarClient", return_value=client):
        done = await hass.config_entries.subentries.async_configure(flow_id, NEW_PROFILE)
        await hass.async_block_till_done()
    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert "blueprint_url" in done["description_placeholders"]
    assert entry_profiles(entry)["morning"]["device_id"] == "2"


async def test_first_profile_form_opens_even_if_the_server_just_went_down(hass: HomeAssistant):
    with (
        patch("custom_components.bus_monitor.config_flow.TraccarClient", return_value=_client()),
        patch(
            "custom_components.bus_monitor.TraccarClient",
            return_value=_client(login_exc=CannotConnect("down")),
        ),
    ):
        result = await _traccar_form(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CONN)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"devices": ["1"]})
        await hass.async_block_till_done()
    assert result["result"].state is ConfigEntryState.SETUP_RETRY
    form = await hass.config_entries.subentries.async_configure(result["next_flow"][1])
    assert form["step_id"] == "user"
    assert suggested(form, "device") == "1"


async def test_failed_profile_form_keeps_what_was_typed(hass: HomeAssistant):
    entry = await _setup(hass, _client())
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "bus_profile"), context={"source": "user"}
    )
    # "Morning" is taken here, so it isn't suggested.
    assert suggested(result, "name") is None
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {k: v for k, v in {**NEW_PROFILE, "name": "Afternoon"}.items() if k != "location"}
    )
    assert result["errors"] == {"base": "location_required"}
    assert suggested(result, "name") == "Afternoon"


@pytest.mark.parametrize(
    ("exc", "errors"),
    [
        (InvalidAuth, {"base": "invalid_auth"}),
        (CannotConnect, {"base_url": "cannot_connect"}),
        (NotTraccar, {"base_url": "not_traccar"}),
    ],
)
async def test_config_flow_errors(hass: HomeAssistant, exc, errors):
    with patch(
        "custom_components.bus_monitor.config_flow.TraccarClient",
        return_value=_client(login_exc=exc),
    ):
        result = await _traccar_form(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CONN)
    assert result["errors"] == errors
    assert suggested(result, "base_url") == CONN["base_url"]
    assert suggested(result, "password") is None


async def test_config_flow_no_vehicles(hass: HomeAssistant):
    client = _client()
    client.devices.return_value = []
    with patch("custom_components.bus_monitor.config_flow.TraccarClient", return_value=client):
        result = await _traccar_form(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CONN)
    assert result["errors"] == {"base": "no_devices"}


async def test_config_flow_rejects_what_cant_be_an_address(hass: HomeAssistant):
    result = await _traccar_form(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**CONN, "base_url": "ask the bus company"}
    )
    assert result["errors"] == {"base_url": "invalid_url"}


async def test_config_flow_stores_the_normalised_address(hass: HomeAssistant, aioclient_mock):
    aioclient_mock.get("https://gps.example:8082/api/server", exc=TimeoutError())
    aioclient_mock.get("http://gps.example:8082/api/server", json={"version": "4.1"})
    aioclient_mock.post("http://gps.example:8082/api/session", json={"id": 1})
    aioclient_mock.get(
        "http://gps.example:8082/api/devices", json=[{"id": 1, "name": "Bus 12"}]
    )
    with (
        patch(
            "custom_components.bus_monitor.config_flow.async_create_clientsession",
            return_value=async_get_clientsession(hass),
        ),
        patch("custom_components.bus_monitor.TraccarClient", return_value=_client()),
    ):
        result = await _traccar_form(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"base_url": " gps.example:8082/login ", "username": " u ", "password": " p "},
        )
        assert result["step_id"] == "devices"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"devices": ["1"]})
        await hass.async_block_till_done()
    assert result["data"] == {**DATA, "password": " p "}
    assert result["result"].unique_id == "http://gps.example:8082|u"


async def test_same_server_pasted_differently_is_already_configured(hass: HomeAssistant):
    MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="http://gps.example:8082|u", data=DATA
    ).add_to_hass(hass)
    with patch("custom_components.bus_monitor.config_flow.TraccarClient", return_value=_client()):
        result = await _traccar_form(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {**CONN, "base_url": "http://GPS.example:8082/login"}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


PROFILE = {
    "device_id": "1",
    "name": "Morning",
    "stop": {"lat": 40.0, "lon": -75.0, "radius_m": 75, "expected_arrival": None, "late_grace_min": 5},
    "checkpoints": [{"label": "5 min", "minutes": 5, "lat": 39.990, "lon": -75.0, "radius_m": 100, "announce": True}],
    "active_start": "00:00",
    "active_end": "23:59",
    "weekdays": [0, 1, 2, 3, 4, 5, 6],
}


async def _setup(hass, client, profiles=None):
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, data=DATA, options={"profiles": profiles or {"morning": PROFILE}}
    )
    entry.add_to_hass(hass)
    with patch("custom_components.bus_monitor.TraccarClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


def _profile(entry, pid="morning"):
    return entry_profiles(entry)[pid]


async def _open_profile(hass, entry, pid, step):
    """Open a profile's ⋮ → Reconfigure and pick a menu item."""
    sub = profile_subentries(entry)[pid]
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "bus_profile"),
        context={"source": "reconfigure", "subentry_id": sub.subentry_id},
    )
    assert result["type"] is FlowResultType.MENU
    return await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": step}
    )


async def _reconfigure(hass, entry, client, pid, step, user_input):
    with patch("custom_components.bus_monitor.TraccarClient", return_value=client):
        result = await _open_profile(hass, entry, pid, step)
        result = await hass.config_entries.subentries.async_configure(result["flow_id"], user_input)
        await hass.async_block_till_done()
    return result


def _saved(result) -> bool:
    return result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"


def _pos(lat, at):
    return Position("1", lat, -75.0, at, speed_mps=5, course=0.0)


async def test_setup_creates_entities_and_fires_alert(hass: HomeAssistant):
    now = datetime.now(UTC)
    client = _client([_pos(39.980, now - timedelta(seconds=30))])
    entry = await _setup(hass, client)

    assert hass.states.get("device_tracker.morning_bus") is not None
    assert hass.states.get("sensor.morning_status").state == "en_route"

    events = []
    hass.bus.async_listen(EVENT_ALERT, events.append)
    client.positions.return_value = [_pos(39.9905, now)]
    async_fire_time_changed(hass, datetime.now(UTC) + timedelta(seconds=30))
    await hass.async_block_till_done()

    assert [e.data["label"] for e in events] == ["5 min"]
    assert hass.states.get("sensor.morning_status").state == "near"
    assert entry.runtime_data.last_alert["morning"].minutes == 5


async def test_suggest_service_without_data_returns_empty(hass: HomeAssistant):
    await _setup(hass, _client([_pos(39.98, datetime.now(UTC))]))
    resp = await hass.services.async_call(
        DOMAIN, "suggest_checkpoints", {"profile": "morning"}, blocking=True, return_response=True
    )
    assert resp["trips_recorded"] == 0 and resp["suggestions"] == []


async def test_geocoder_parses_caches_and_reports_errors(hass: HomeAssistant, aioclient_mock):
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    from custom_components.bus_monitor.geocoder import OVERPASS_URLS, GeocodeError, OverpassGeocoder
    from tests.test_streets import OVERPASS

    aioclient_mock.post("https://overpass-api.de/api/interpreter", json=OVERPASS)
    geo = OverpassGeocoder(async_get_clientsession(hass))
    with patch("custom_components.bus_monitor.geocoder.MIN_INTERVAL_S", 0):
        first = await geo.ways_near(40.0015, -75.0)
        again = await geo.ways_near(40.0016, -75.0)  # same cell -> cache
    assert len(first) == 4 and [w.name for w in again] == [w.name for w in first]
    assert aioclient_mock.call_count == 1

    aioclient_mock.clear_requests()
    for url in OVERPASS_URLS:
        aioclient_mock.post(url, status=429)
    with patch("custom_components.bus_monitor.geocoder.MIN_INTERVAL_S", 0):
        try:
            await geo.ways_near(41.0, -75.0)
        except GeocodeError as err:
            assert "HTTP 429" in str(err)
        else:
            raise AssertionError("expected GeocodeError")
        assert aioclient_mock.call_count == len(OVERPASS_URLS)  # every mirror tried
        # backing off: the next lookup fails fast without calling the servers
        try:
            await geo.ways_near(42.0, -75.0)
        except GeocodeError:
            pass
        assert aioclient_mock.call_count == len(OVERPASS_URLS)


async def test_geocoder_falls_back_to_mirror_and_cache_persists(hass: HomeAssistant, aioclient_mock):
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    from custom_components.bus_monitor.geocoder import OVERPASS_URLS, OverpassGeocoder
    from tests.test_streets import OVERPASS

    aioclient_mock.post(OVERPASS_URLS[0], status=502)
    aioclient_mock.post(OVERPASS_URLS[1], json=OVERPASS)
    saved = []
    geo = OverpassGeocoder(async_get_clientsession(hass), on_change=lambda: saved.append(1))
    with patch("custom_components.bus_monitor.geocoder.MIN_INTERVAL_S", 0):
        ways = await geo.ways_near(40.0015, -75.0)
    assert len(ways) == 4 and saved == [1]
    # a new geocoder built from the saved cache answers without any request
    aioclient_mock.clear_requests()
    again = await OverpassGeocoder(async_get_clientsession(hass), cache=geo.cache).ways_near(40.0012, -75.0004)
    assert sorted(w.name for w in again) == sorted(w.name for w in ways)
    assert aioclient_mock.call_count == 0


async def test_describe_location_service_speaks_and_returns_text(hass: HomeAssistant):
    from custom_components.bus_monitor.streets import parse_overpass
    from tests.test_streets import OVERPASS

    now = datetime.now(UTC)
    entry = await _setup(hass, _client([Position("1", 40.0015, -75.0, now, speed_mps=8, course=0.0)]))
    entry.runtime_data.geocoder = AsyncMock()
    entry.runtime_data.geocoder.ways_near = AsyncMock(return_value=parse_overpass(OVERPASS))
    speak = async_mock_service(hass, "tts", "speak")

    resp = await hass.services.async_call(
        DOMAIN,
        "describe_location",
        {"profile": "morning", "tts_entity": "tts.test", "media_player_entity": ["media_player.kitchen"]},
        blocking=True,
        return_response=True,
    )
    assert resp["street"] == "Oak Ave"
    assert (resp["cross_street_behind"], resp["cross_street_ahead"]) == ("3rd St", "5th St")
    assert resp["text"].startswith("Bus 12 is on Oak Avenue between 3rd Street and 5th Street")
    assert speak[0].data["message"] == resp["text"]
    assert speak[0].data["media_player_entity_id"] == ["media_player.kitchen"]


def _stub_streets(entry):
    from custom_components.bus_monitor.streets import parse_overpass
    from tests.test_streets import OVERPASS

    entry.runtime_data.geocoder = AsyncMock()
    entry.runtime_data.geocoder.ways_near = AsyncMock(return_value=parse_overpass(OVERPASS))


async def test_services_find_the_profile_by_name_or_alone(hass: HomeAssistant):
    from homeassistant.exceptions import ServiceValidationError

    now = datetime.now(UTC)
    entry = await _setup(hass, _client([Position("1", 40.0015, -75.0, now, speed_mps=8, course=0.0)]))
    _stub_streets(entry)

    async def describe(data):
        return await hass.services.async_call(
            DOMAIN, "describe_location", data, blocking=True, return_response=True
        )

    # one profile: it can be left out, or given by id or by name in any case
    for data in ({}, {"profile": "morning"}, {"profile": "Morning"}, {"profile": " MORNING "}):
        assert (await describe(data))["known"] is True
    await hass.services.async_call(DOMAIN, "reset_trip", {}, blocking=True)
    with pytest.raises(ServiceValidationError, match="Profiles: Morning"):
        await describe({"profile": "afternoon"})


async def test_services_pick_the_current_or_next_run(hass: HomeAssistant, freezer):
    from homeassistant.util import dt as dt_util

    tz = dt_util.get_default_time_zone()
    freezer.move_to(datetime(2026, 12, 9, 8, 0, tzinfo=tz))  # a Wednesday
    morning = {**PROFILE, "active_start": "08:15", "active_end": "09:00", "weekdays": [0, 1, 2, 3, 4]}
    afternoon = {
        **PROFILE, "name": "After School", "active_start": "16:00", "active_end": "17:00",
        "weekdays": [0, 1, 2, 3],
    }
    entry = await _setup(
        hass,
        _client([Position("1", 40.0015, -75.0, datetime.now(UTC), speed_mps=8, course=0.0)]),
        {"morning": morning, "after_school": afternoon},
    )
    _stub_streets(entry)
    picked = []
    real = entry.runtime_data.reset_trip
    entry.runtime_data.reset_trip = lambda pid: (picked.append(pid), real(pid))

    for when, expected in (
        (datetime(2026, 12, 9, 7, 0), "morning"),  # before school
        (datetime(2026, 12, 9, 8, 30), "morning"),  # during the morning run
        (datetime(2026, 12, 9, 9, 20), "morning"),  # the morning run just ended
        (datetime(2026, 12, 9, 11, 0), "after_school"),  # the afternoon run is next
        (datetime(2026, 12, 9, 16, 30), "after_school"),  # during the afternoon run
        (datetime(2026, 12, 9, 23, 0), "morning"),  # tomorrow morning is next
        (datetime(2026, 12, 11, 15, 0), "morning"),  # Friday: no afternoon run
    ):
        freezer.move_to(when.replace(tzinfo=tz))
        picked.clear()
        await hass.services.async_call(DOMAIN, "reset_trip", {}, blocking=True)
        assert picked == [expected], when

    resp = await hass.services.async_call(
        DOMAIN, "describe_location", {"profile": "after school"}, blocking=True, return_response=True
    )
    assert resp["known"] is True


async def test_services_skip_a_profile_whose_school_year_ended(hass: HomeAssistant, freezer):
    from homeassistant.util import dt as dt_util

    freezer.move_to(datetime(2026, 12, 9, 8, 30, tzinfo=dt_util.get_default_time_zone()))
    window = {"active_start": "08:15", "active_end": "09:00", "weekdays": [0, 1, 2, 3, 4]}
    last_year = {**PROFILE, **window, "name": "Last Year", "season_end": "2026-06-30"}
    this_year = {**PROFILE, **window, "name": "This Year", "season_end": "2027-06-30"}
    entry = await _setup(
        hass,
        _client([Position("1", 40.0015, -75.0, datetime.now(UTC), speed_mps=8, course=0.0)]),
        {"last_year": last_year, "this_year": this_year},
    )
    picked = []
    real = entry.runtime_data.reset_trip
    entry.runtime_data.reset_trip = lambda pid: (picked.append(pid), real(pid))
    await hass.services.async_call(DOMAIN, "reset_trip", {}, blocking=True)
    assert picked == ["this_year"]


async def test_checkpoint_from_bus_position_keeps_map_radius(hass: HomeAssistant):
    now = datetime.now(UTC)
    client = _client([_pos(39.9871, now)])
    entry = await _setup(hass, client)

    result = await _reconfigure(
        hass, entry, client, "morning", "add_checkpoint",
        {
            "label": "10 minutes away",
            "minutes": 10,
            "location": {"latitude": 1.0, "longitude": 2.0, "radius": 300},
            "use_bus_position": True,
            "announce": True,
        },
    )

    assert _saved(result)
    cp = _profile(entry)["checkpoints"][-1]
    assert (cp["lat"], cp["lon"], cp["radius_m"]) == (39.9871, -75.0, 300)
    # The entry must have been saved and reloaded, so the running tracker sees it.
    tracker = entry.runtime_data.trackers["morning"]
    assert "10 minutes away" in [c.label for c in tracker.config.checkpoints]
    assert hass.states.get("sensor.morning_10_minutes_away_actual_minutes") is not None


async def test_remove_checkpoint_is_saved(hass: HomeAssistant):
    client = _client([_pos(39.98, datetime.now(UTC))])
    entry = await _setup(hass, client)
    await _reconfigure(hass, entry, client, "morning", "remove_checkpoints", {"checkpoints": ["5 min"]})
    assert entry.runtime_data.trackers["morning"].config.checkpoints == ()


async def test_reload_while_bus_at_stop_does_not_repeat_arrival(hass: HomeAssistant):
    now = datetime.now(UTC)
    client = _client([Position("1", 40.0, -75.0, now, speed_mps=0, course=0.0)])
    events = []
    hass.bus.async_listen(EVENT_ALERT, events.append)
    entry = await _setup(hass, client)
    assert hass.states.get("sensor.morning_status").state == "arrived"

    client.positions.return_value = [Position("1", 40.0, -75.0, now + timedelta(seconds=10), speed_mps=0)]
    with patch("custom_components.bus_monitor.TraccarClient", return_value=client):
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert events == []


async def test_alert_event_names_the_bus(hass: HomeAssistant):
    now = datetime.now(UTC)
    client = _client([_pos(39.980, now - timedelta(seconds=30))])
    await _setup(hass, client)
    events = []
    hass.bus.async_listen(EVENT_ALERT, events.append)
    client.positions.return_value = [_pos(39.9905, now)]
    async_fire_time_changed(hass, datetime.now(UTC) + timedelta(seconds=30))
    await hass.async_block_till_done()
    assert (events[0].data["bus"], events[0].data["profile_name"]) == ("Bus 12", "Morning")


async def test_panel_registered_and_websocket_api(hass: HomeAssistant, hass_ws_client):
    from homeassistant.components.frontend import DATA_PANELS

    from custom_components.bus_monitor.calibration import TripRecord

    now = datetime.now(UTC)
    entry = await _setup(hass, _client([_pos(39.98, now)]))
    assert "bus-monitor" in hass.data[DATA_PANELS]
    assert hass.data[DATA_PANELS]["bus-monitor"].sidebar_icon == "busmonitor:bus"

    trail = [(now + timedelta(seconds=15 * i), 39.98 + i * 0.0004, -75.0, 5.0) for i in range(10)]
    entry.runtime_data.recorder.trips.append(TripRecord("morning", "2026-10-19", trail[-1][0], {}, trail))

    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "bus_monitor/overview"})
    ov = (await ws.receive_json())["result"]
    prof = ov["profiles"][0]
    assert ov["can_edit"] and prof["id"] == "morning" and prof["bus"] == "Bus 12"
    assert prof["tracker_entity"] == "device_tracker.morning_bus" and prof["trips"] == 1

    await ws.send_json({"id": 2, "type": "bus_monitor/route", "profile": "morning"})
    route = (await ws.receive_json())["result"]
    assert route["trips"] == 1 and len(route["latest"]["path"]) == 10
    assert route["heatmap"]["cells"] and all(c[2] == 1.0 for c in route["heatmap"]["cells"])
    # trail spans 135 s ending at arrival: 1 and 2 minutes before the stop are on it
    marks = {m["minutes"]: m for m in route["minute_marks"]}
    assert sorted(marks) == [1, 2]
    assert marks[1]["lat"] > marks[2]["lat"]  # heading north: 1 min out is closer to the stop

    new = [{"label": "10 min", "minutes": 10, "lat": 39.97, "lon": -75.0, "radius_m": 50, "announce": True}]
    with patch("custom_components.bus_monitor.TraccarClient", return_value=entry.runtime_data.client):
        await ws.send_json({"id": 3, "type": "bus_monitor/set_checkpoints", "profile": "morning", "checkpoints": new})
        assert (await ws.receive_json())["success"]
        await hass.async_block_till_done()
    assert [c.label for c in entry.runtime_data.trackers["morning"].config.checkpoints] == ["10 min"]

    dup = new + [dict(new[0])]
    await ws.send_json({"id": 4, "type": "bus_monitor/set_checkpoints", "profile": "morning", "checkpoints": dup})
    assert not (await ws.receive_json())["success"]


async def test_panel_can_be_hidden(hass: HomeAssistant):
    from homeassistant.components.frontend import DATA_PANELS

    client = _client([_pos(39.98, datetime.now(UTC))])
    entry = await _setup(hass, client)
    with patch("custom_components.bus_monitor.TraccarClient", return_value=client):
        hass.config_entries.async_update_entry(entry, options={**entry.options, "show_panel": False})
        await hass.async_block_till_done()
    assert "bus-monitor" not in hass.data[DATA_PANELS]


async def test_restart_after_arrival_does_not_announce_late(hass: HomeAssistant, hass_storage):
    """Reproduces the 'Morning is late' announcement after a restart post-arrival."""
    from homeassistant.util import dt as dt_util

    local_now = dt_util.now()
    profile = {
        **PROFILE,
        "stop": {**PROFILE["stop"], "expected_arrival": (local_now - timedelta(minutes=30)).strftime("%H:%M")},
    }
    hass_storage["bus_monitor.trips.restart_test"] = {
        "version": 1,
        "key": "bus_monitor.trips.restart_test",
        "data": {
            "trips": [],
            "state": {
                "morning": {
                    "date": local_now.date().isoformat(),
                    "status": "arrived",
                    "fired": ["5 min"],
                    "crossings": {},
                    "arrival": (local_now - timedelta(minutes=25)).isoformat(),
                    "late_fired": False,
                    "offline_fired": False,
                }
            },
        },
    }
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, entry_id="restart_test", data=DATA, options={"profiles": {"morning": profile}}
    )
    entry.add_to_hass(hass)
    events = []
    hass.bus.async_listen(EVENT_ALERT, events.append)
    # bus has left the stop and is driving away
    client = _client([Position("1", 39.98, -75.0, datetime.now(UTC), speed_mps=8, course=180.0)])
    with patch("custom_components.bus_monitor.TraccarClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    async_fire_time_changed(hass, datetime.now(UTC) + timedelta(seconds=30))
    await hass.async_block_till_done()
    assert events == []
    assert hass.states.get("binary_sensor.morning_running_late").state == "off"
    assert hass.states.get("sensor.morning_status").state == "arrived"


async def test_measured_leads_need_three_trips(hass: HomeAssistant):
    from custom_components.bus_monitor.calibration import TripRecord

    entry = await _setup(hass, _client([_pos(39.98, datetime.now(UTC))]))
    coord = entry.runtime_data
    tracker = coord.trackers["morning"]

    def trip(day: int) -> TripRecord:
        crossed = datetime(2026, 10, day, 7, 0, tzinfo=UTC)
        trail = [(crossed, 39.99, -75.0, 5.0), (crossed + timedelta(minutes=7), 40.0, -75.0, 5.0)]
        return TripRecord("morning", f"2026-10-{day:02d}", crossed + timedelta(minutes=7), {"5 min": crossed}, trail)

    coord.recorder.trips = [trip(20), trip(21)]
    coord._update_leads(tracker)
    assert tracker.lead_minutes == {}  # 2 trips: keep the nominal 5 minutes
    coord.recorder.trips.append(trip(22))
    coord._update_leads(tracker)
    assert tracker.lead_minutes == {"5 min": 7.0}


async def test_street_name_websocket(hass: HomeAssistant, hass_ws_client):
    from custom_components.bus_monitor.streets import parse_overpass
    from tests.test_streets import OVERPASS

    await _setup(hass, _client([_pos(39.98, datetime.now(UTC))]))
    geo = hass.data[DOMAIN]["geocoder"]
    with patch.object(geo, "ways_near", AsyncMock(return_value=parse_overpass(OVERPASS))):
        ws = await hass_ws_client(hass)
        await ws.send_json({"id": 1, "type": "bus_monitor/street_name", "lat": 40.0004, "lon": -75.0, "bearing": 0})
        res = (await ws.receive_json())["result"]
    assert res["name"] == "3rd Street" and res["street"] == "Oak Ave"


def _line_trip(days_ago: int, profile: str = "morning"):
    """A recorded trip from a few days back (recent: older trips age out when loaded)."""
    from custom_components.bus_monitor.calibration import TripRecord

    t0 = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=days_ago)
    trail = [(t0 + timedelta(seconds=15 * i), 39.970 + i * 0.0005, -75.0, 5.0) for i in range(61)]
    return TripRecord(profile, t0.date().isoformat(), trail[-1][0], {}, trail)


async def test_auto_placed_checkpoint_moves_to_typical_spot_without_reload(hass: HomeAssistant, hass_storage, hass_ws_client):
    hass_storage["bus_monitor.trips.auto_test"] = {
        "version": 1,
        "key": "bus_monitor.trips.auto_test",
        "data": {"trips": [_line_trip(d).as_dict() for d in range(1, 7)]},
    }
    profile = {
        **PROFILE,
        "checkpoints": [
            {"label": "5 min", "minutes": 5, "lat": 39.95, "lon": -75.01, "radius_m": 60, "announce": True, "auto_place": True},
            {"label": "Oak", "minutes": 0, "lat": 39.985, "lon": -75.0, "radius_m": 40, "announce": True, "kind": "street"},
        ],
    }
    entry = MockConfigEntry(domain=DOMAIN, entry_id="auto_test", data={**CONN, "devices": [1]}, options={"profiles": {"morning": profile}})
    entry.add_to_hass(hass)
    with patch("custom_components.bus_monitor.TraccarClient", return_value=_client([_pos(39.9, datetime.now(UTC))])):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    cp = entry.runtime_data.trackers["morning"].config.checkpoints[0]
    assert abs(cp.lat - 39.990) < 0.0002 and abs(cp.lon + 75.0) < 1e-6  # moved onto the route, 5 min out
    assert _profile(entry)["checkpoints"][0]["lat"] == 39.95  # user's setting untouched
    assert entry.runtime_data.trackers["morning"].lead_minutes == {}  # auto/street: nominal leads

    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "bus_monitor/overview"})
    cps = (await ws.receive_json())["result"]["profiles"][0]["checkpoints"]
    assert cps[0]["auto_place"] and cps[0]["auto_trips"] == 6 and abs(cps[0]["lat"] - 39.990) < 0.0002
    assert cps[1]["kind"] == "street" and cps[1]["auto_trips"] is None


async def test_set_checkpoints_round_trips_kind_and_auto_place(hass: HomeAssistant, hass_ws_client):
    entry = await _setup(hass, _client([_pos(39.98, datetime.now(UTC))]))
    new = [
        {"label": "10 min", "minutes": 10, "lat": 39.97, "lon": -75.0, "radius_m": 50, "announce": True, "kind": "time", "auto_place": True},
        {"label": "Elm Street", "minutes": 0, "lat": 39.985, "lon": -75.0, "radius_m": 40, "announce": True, "kind": "street"},
    ]
    ws = await hass_ws_client(hass)
    with patch("custom_components.bus_monitor.TraccarClient", return_value=entry.runtime_data.client):
        await ws.send_json({"id": 1, "type": "bus_monitor/set_checkpoints", "profile": "morning", "checkpoints": new})
        assert (await ws.receive_json())["success"]
        await hass.async_block_till_done()
    saved = _profile(entry)["checkpoints"]
    assert [(c["kind"], c["auto_place"]) for c in saved] == [("time", True), ("street", False)]
    cfg = entry.runtime_data.trackers["morning"].config
    assert [c.kind for c in cfg.checkpoints] == ["time", "street"]


async def test_street_name_falls_back_to_nominatim_cross_street(hass: HomeAssistant, hass_ws_client, aioclient_mock):
    from custom_components.bus_monitor.geo import offset_point
    from custom_components.bus_monitor.geocoder import NOMINATIM_URL, GeocodeError

    await _setup(hass, _client([_pos(39.98, datetime.now(UTC))]))
    lat, lon, bearing = 40.0, -75.0, 270.0  # heading west along Oak Avenue

    def reply(la, lo, road):
        params = {"format": "jsonv2", "lat": f"{la:.6f}", "lon": f"{lo:.6f}", "zoom": "17", "layer": "address"}
        aioclient_mock.get(NOMINATIM_URL, params=params, json={"address": {"road": road}})

    reply(lat, lon, "Oak Avenue")
    reply(*offset_point(lat, lon, 0.0, 35), "East 5th Street")
    geo = hass.data[DOMAIN]["geocoder"]
    with (
        patch.object(geo, "ways_near", AsyncMock(side_effect=GeocodeError("HTTP 504"))),
        patch("custom_components.bus_monitor.geocoder.NOMINATIM_MIN_INTERVAL_S", 0),
    ):
        ws = await hass_ws_client(hass)
        await ws.send_json({"id": 1, "type": "bus_monitor/street_name", "lat": lat, "lon": lon, "bearing": bearing})
        res = (await ws.receive_json())["result"]
    assert (res["name"], res["street"], res["source"]) == ("East 5th Street", "Oak Avenue", "nominatim")


async def _edit(hass, entry, client, profile, changes):
    with patch("custom_components.bus_monitor.TraccarClient", return_value=client):
        result = await _open_profile(hass, entry, profile, "profile")
        assert result["step_id"] == "profile"
        current = {
            "name": "Morning",
            "device": "1",
            "location": {"latitude": 40.0, "longitude": -75.0, "radius": 75},
            "late_grace_min": 5,
            "active_start": "00:00:00",
            "active_end": "23:59:00",
            "weekdays": ["0", "1", "2", "3", "4", "5", "6"],
            "offline_after_min": 0,
        }
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], {**current, **changes}
        )
        await hass.async_block_till_done()
    return result


async def test_edit_profile_renames_and_keeps_id_checkpoints_and_entities(hass: HomeAssistant):
    client = _client([_pos(39.98, datetime.now(UTC))])
    entry = await _setup(hass, client)
    status_id = "sensor.morning_status"
    assert hass.states.get(status_id) is not None

    result = await _edit(
        hass, entry, client, "morning",
        {"name": "Daniel's ride", "active_start": "06:15:00", "weekdays": ["0", "2", "4"]},
    )

    assert _saved(result)
    profile = _profile(entry)  # same id
    assert profile_subentries(entry)["morning"].title == "Daniel's ride"
    assert profile["name"] == "Daniel's ride"
    assert (profile["active_start"], profile["weekdays"]) == ("06:15", [0, 2, 4])
    assert [c["label"] for c in profile["checkpoints"]] == ["5 min"]
    assert entry.runtime_data.trackers["morning"].config.name == "Daniel's ride"
    state = hass.states.get(status_id)  # entity id unchanged, display name updated
    assert state is not None and "Daniel's ride" in state.attributes["friendly_name"]


async def test_edit_profile_rejects_another_profiles_name(hass: HomeAssistant):
    client = _client([_pos(39.98, datetime.now(UTC))])
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        data=DATA,
        options={"profiles": {"morning": PROFILE, "afternoon": {**PROFILE, "name": "Afternoon"}}},
    )
    entry.add_to_hass(hass)
    with patch("custom_components.bus_monitor.TraccarClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    result = await _edit(hass, entry, client, "morning", {"name": "afternoon"})
    assert result["errors"] == {"name": "name_exists"}
    assert _profile(entry)["name"] == "Morning"


async def test_edit_profile_moves_the_stop(hass: HomeAssistant):
    client = _client([_pos(39.98, datetime.now(UTC))])
    entry = await _setup(hass, client)
    await _edit(
        hass, entry, client, "morning",
        {
            "location": {"latitude": 40.01, "longitude": -75.02, "radius": 120},
            "expected_arrival": "07:40:00",
            "late_grace_min": 3,
        },
    )
    stop = _profile(entry)["stop"]
    assert (stop["lat"], stop["lon"], stop["radius_m"]) == (40.01, -75.02, 120)
    assert (stop["expected_arrival"], stop["late_grace_min"]) == ("07:40", 3)
    cfg = entry.runtime_data.trackers["morning"].config
    assert (cfg.stop.lat, cfg.stop.radius_m) == (40.01, 120)


async def test_announce_as_is_spoken_in_alerts_and_where_is_the_bus(hass: HomeAssistant):
    now = datetime.now(UTC)
    client = _client([_pos(39.980, now - timedelta(seconds=30))])
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        data=DATA,
        options={"profiles": {"morning": {**PROFILE, "announce_as": "Daniel's bus"}}},
    )
    entry.add_to_hass(hass)
    with patch("custom_components.bus_monitor.TraccarClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    events = []
    hass.bus.async_listen(EVENT_ALERT, events.append)
    client.positions.return_value = [_pos(39.9905, now)]
    async_fire_time_changed(hass, datetime.now(UTC) + timedelta(seconds=30))
    await hass.async_block_till_done()
    assert events[0].data["bus"] == "Daniel's bus"
    assert events[0].data["message"] == "Daniel's bus is about 5 minutes away."

    entry.runtime_data.geocoder = AsyncMock()
    entry.runtime_data.geocoder.ways_near = AsyncMock(return_value=[])
    resp = await hass.services.async_call(
        DOMAIN, "describe_location", {"profile": "morning"}, blocking=True, return_response=True
    )
    assert resp["text"].startswith("Daniel's bus ")


async def test_edit_sets_and_clears_announce_as(hass: HomeAssistant):
    client = _client([_pos(39.98, datetime.now(UTC))])
    entry = await _setup(hass, client)
    await _edit(hass, entry, client, "morning", {"announce_as": "  Daniel's bus "})
    assert _profile(entry)["announce_as"] == "Daniel's bus"
    assert entry.runtime_data.trackers["morning"].config.bus_name == "Daniel's bus"

    await _edit(hass, entry, client, "morning", {"announce_as": ""})
    assert entry.runtime_data.trackers["morning"].config.bus_name == "Bus 12"  # vehicle name


async def test_profile_name_must_be_unique_across_entries(hass: HomeAssistant):
    client = _client([_pos(39.98, datetime.now(UTC))])
    await _setup(hass, client)  # has "Morning"
    other = MockConfigEntry(domain=DOMAIN, version=2, data={**DATA, "username": "u2"}, options={})
    other.add_to_hass(hass)
    with patch("custom_components.bus_monitor.TraccarClient", return_value=client):
        await hass.config_entries.async_setup(other.entry_id)
        await hass.async_block_till_done()
        result = await hass.config_entries.subentries.async_init(
            (other.entry_id, "bus_profile"), context={"source": "user"}
        )
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {
                "name": "morning",
                "device": "1",
                "location": {"latitude": 40.0, "longitude": -75.0, "radius": 75},
                "late_grace_min": 5,
                "active_start": "06:00:00",
                "active_end": "09:00:00",
                "weekdays": ["0"],
                "offline_after_min": 0,
            },
        )
    assert result["errors"] == {"name": "name_exists"}


async def test_edit_profile_can_switch_to_a_bus_not_picked_at_setup(hass: HomeAssistant):
    """New school year, new bus: any vehicle on the account can be chosen, no re-setup."""
    client = _client([_pos(39.98, datetime.now(UTC)), Position("2", 39.95, -75.0, datetime.now(UTC))])
    entry = await _setup(hass, client)
    assert hass.states.get("device_tracker.morning_bus").attributes["latitude"] == 39.98

    with patch("custom_components.bus_monitor.TraccarClient", return_value=client):
        result = await _open_profile(hass, entry, "morning", "profile")
    options = result["data_schema"].schema["device"].config["options"]
    assert [(o["value"], o["label"]) for o in options] == [("1", "Bus 12"), ("2", "Bus 34")]

    await _edit(hass, entry, client, "morning", {"device": "2"})
    await hass.async_block_till_done()
    assert entry.data["devices"] == ["1"]  # the connection is untouched
    coord = entry.runtime_data
    assert coord.trackers["morning"].config.device_id == "2" and "2" in coord.device_ids
    assert coord.trackers["morning"].config.bus_name == "Bus 34"
    assert hass.states.get("device_tracker.morning_bus").attributes["latitude"] == 39.95
    assert hass.states.get("sensor.morning_status") is not None  # entity ids are kept


# --- profiles as subentries ------------------------------------------------------------

async def test_profiles_move_to_subentries_and_keep_their_entity_ids(hass: HomeAssistant):
    """Upgrading from profiles in the options: each becomes a subentry; entity ids stay."""
    from homeassistant.helpers import entity_registry as er

    entry = MockConfigEntry(
        domain=DOMAIN, version=2, minor_version=2, data=DATA,
        options={"profiles": {"morning": {**PROFILE, "season_end": "2099-06-30"}}, "scan_interval": 20},
    )
    entry.add_to_hass(hass)
    reg = er.async_get(hass)
    old = reg.async_get_or_create(
        "sensor", DOMAIN, f"{entry.entry_id}_morning_status",
        config_entry=entry, suggested_object_id="bus_12_morning_status",
    )
    with patch("custom_components.bus_monitor.TraccarClient", return_value=_client([_pos(39.98, datetime.now(UTC))])):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.minor_version == 3
    assert entry.options == {"scan_interval": 20}
    sub = profile_subentries(entry)["morning"]
    assert (sub.title, sub.unique_id, sub.data["name"]) == ("Morning", "morning", "Morning")
    moved = reg.async_get(old.entity_id)
    assert moved.entity_id == "sensor.bus_12_morning_status" and moved.config_subentry_id == sub.subentry_id
    assert hass.states.get("sensor.bus_12_morning_status") is not None


async def test_add_bus_profile_creates_a_subentry(hass: HomeAssistant):
    client = _client([_pos(39.98, datetime.now(UTC))])
    entry = await _setup(hass, client)
    with patch("custom_components.bus_monitor.TraccarClient", return_value=client):
        result = await hass.config_entries.subentries.async_init(
            (entry.entry_id, "bus_profile"), context={"source": "user"}
        )
        assert result["step_id"] == "user"
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {
                "name": "Afternoon",
                "device": "1",
                "location": {"latitude": 40.0, "longitude": -75.0, "radius": 75},
                "late_grace_min": 5,
                "active_start": "15:00:00",
                "active_end": "16:30:00",
                "weekdays": ["0", "1", "2", "3", "4"],
                "offline_after_min": 0,
            },
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    sub = profile_subentries(entry)["afternoon"]
    assert sub.title == "Afternoon" and sub.data["checkpoints"] == []
    assert set(entry.runtime_data.trackers) == {"morning", "afternoon"}
    assert hass.states.get("sensor.afternoon_status") is not None


async def test_deleting_a_profile_removes_only_its_entities(hass: HomeAssistant):
    from homeassistant.helpers import entity_registry as er

    client = _client([_pos(39.98, datetime.now(UTC))])
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, data=DATA,
        options={"profiles": {"morning": PROFILE, "afternoon": {**PROFILE, "name": "Afternoon"}}},
    )
    entry.add_to_hass(hass)
    with patch("custom_components.bus_monitor.TraccarClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        hass.config_entries.async_remove_subentry(entry, profile_subentries(entry)["afternoon"].subentry_id)
        await hass.async_block_till_done()

    reg = er.async_get(hass)
    assert reg.async_get("sensor.afternoon_status") is None
    assert reg.async_get("sensor.morning_status") is not None
    assert reg.async_get("device_tracker.afternoon_bus") is None
    assert reg.async_get("device_tracker.morning_bus") is not None
    assert set(entry.runtime_data.trackers) == {"morning"}


async def test_upgrade_removes_the_bus_device_outside_the_profiles(hass: HomeAssistant):
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    entry = MockConfigEntry(
        domain=DOMAIN, version=2, data=DATA,
        options={"profiles": {"morning": PROFILE, "afternoon": {**PROFILE, "name": "Afternoon"}}},
    )
    entry.add_to_hass(hass)
    # what v0.8.2 left: a device per bus, holding the bus's tracker
    bus = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "1")}, name="Bus 12"
    )
    er.async_get(hass).async_get_or_create(
        "device_tracker", DOMAIN, f"{entry.entry_id}_1_tracker", suggested_object_id="bus_12",
        config_entry=entry, device_id=bus.id,
    )
    with patch("custom_components.bus_monitor.TraccarClient", return_value=_client([_pos(39.98, datetime.now(UTC))])):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert sorted(d.name for d in devices) == ["Afternoon", "Morning"]
    assert all(d.config_subentry_id is not None for d in devices)
    reg = er.async_get(hass)
    assert reg.async_get("device_tracker.bus_12") is None
    for pid in ("morning", "afternoon"):
        state = hass.states.get(f"device_tracker.{pid}_bus")
        assert state.attributes["latitude"] == 39.98
        assert reg.async_get(state.entity_id).config_subentry_id == profile_subentries(entry)[pid].subentry_id


async def test_options_are_just_the_connection_settings(hass: HomeAssistant):
    client = _client([_pos(39.98, datetime.now(UTC))])
    entry = await _setup(hass, client)
    with patch("custom_components.bus_monitor.TraccarClient", return_value=client):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["type"] is FlowResultType.FORM and result["step_id"] == "init"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"scan_interval": 20, "show_panel": False}
        )
        await hass.async_block_till_done()
    assert entry.options == {"scan_interval": 20, "show_panel": False}
    assert "morning" in profile_subentries(entry)  # untouched
