"""Real HA registration and lifecycle checks. Run separately from the stub tests."""
import asyncio
import copy
from pathlib import Path
import shutil
from types import MappingProxyType
from unittest.mock import AsyncMock, Mock, patch

import pytest

pytest.importorskip("homeassistant")
from homeassistant.core import HomeAssistant
from homeassistant import loader
from homeassistant.auth import auth_manager_from_config
from homeassistant.config_entries import ConfigEntry, ConfigEntries, ConfigEntryState
from homeassistant.setup import async_setup_component
from homeassistant.helpers import device_registry as dr, entity_registry as er, frame as ha_frame


@pytest.mark.asyncio
async def test_icue_lighting_tracks_led_topology_independently_of_properties(flow_hass, paired_entry):
    from conftest import HELLO
    from homeassistant.exceptions import HomeAssistantError
    from custom_components.what.button import IcueRelease
    from custom_components.what.coordinator import WhatCoordinator
    from custom_components.what.icue_protocol import IcueIndex
    from custom_components.what.light import IcueLight
    from custom_components.what.switch import IcueSwitch

    with patch("custom_components.what.coordinator.async_get_clientsession", return_value=None):
        coordinator = WhatCoordinator(flow_hass, paired_entry)
    coordinator.hello = HELLO
    coordinator.client = AsyncMock()
    coordinator.data = {"icue": {"enabled": True, "connected": True, "control_enabled": True}}
    prop = {"id": 2, "name": "Setting", "writable": True, "value": False}
    device = {"id": "fixture", "model": "Keyboard", "properties": [prop],
              "leds": [{"id": 11, "rgb": [255, 0, 0]}, {"id": 22}]}
    coordinator.icue_index = IcueIndex([device])
    whole = IcueLight(coordinator, device)
    led = IcueLight(coordinator, device, 11)
    release = IcueRelease(coordinator, device)
    switch = IcueSwitch(coordinator, device, prop)
    assert whole.available and led.available and release.available and switch.available
    coordinator.icue_index = IcueIndex([{**device, "leds": []}])
    assert not whole.available and not led.available and not release.available
    assert switch.available
    with pytest.raises(HomeAssistantError):
        await whole.async_turn_off()
    with pytest.raises(HomeAssistantError):
        await release.async_press()
    coordinator.client.command.assert_not_awaited()

    # LED positions are usable even when the SDK reports no current colour.
    coordinator.icue_index = IcueIndex([{**device, "leds": [{"id": 22}]}])
    assert whole.available and not led.available and release.available
    assert whole.channels is None
    await release.async_press()
    coordinator.client.command.assert_awaited_once_with("icue_release", {"device": "fixture"})


@pytest.mark.asyncio
async def test_custom_total_keeps_ha_state_class_after_decrease(flow_hass, paired_entry):
    from conftest import HELLO
    from homeassistant.components.sensor import SensorStateClass
    from custom_components.what.coordinator import WhatCoordinator
    from custom_components.what.protocol import StreamState
    from custom_components.what.sensor import HardwareSensor

    with patch("custom_components.what.coordinator.async_get_clientsession", return_value=None):
        coordinator = WhatCoordinator(flow_hass, paired_entry)
    coordinator.hello = HELLO
    key = "custom_" + "1" * 32
    row = dict(id=key, source="custom", group="Energy", name="Energy balance", unit="kWh",
               type=0, kind="number", available=True, state_class="total", value=12)
    frame = dict(type="snapshot", protocol=2, device_id=paired_entry.unique_id, healthy=True,
                 hwinfo_enabled=True, windows_healthy=True, status="Connected", sample_time=1700000000,
                 sample_age=1, publish_seconds=5, license="pro", sequence=1, sensors=[row],
                 selected_sensor_ids=[key])
    stream = StreamState(metadata_deltas=True)
    coordinator._accept(stream.accept(frame, paired_entry.unique_id, True))
    sensor = HardwareSensor(coordinator, key, coordinator.data["sensors"][0])
    sensor.hass = flow_hass
    assert sensor.state_class is SensorStateClass.TOTAL and sensor.native_value == 12
    delta = dict(frame, type="delta", sequence=2, base_sequence=1, removed=[], sensors=[dict(row, value=9)])
    coordinator._accept(stream.accept(delta, paired_entry.unique_id, True))
    assert sensor.state_class is SensorStateClass.TOTAL and sensor.native_value == 9


@pytest.mark.asyncio
async def test_manual_refresh_preserves_push_availability_and_commands(flow_hass, paired_entry):
    from conftest import HELLO
    from custom_components.what.coordinator import WhatCoordinator, UpdateFailed
    from custom_components.what.sensor import HardwareSensor

    with patch("custom_components.what.coordinator.async_get_clientsession", return_value=None):
        coordinator = WhatCoordinator(flow_hass, paired_entry)
    coordinator.hello = HELLO
    row = dict(id="win_test", source="windows", group="Demo", name="Value", unit="%",
               kind="number", available=True, value=42)
    coordinator._accept({"sensors": [row], "controls": {"permissions": {"media": True}}})
    sensor = HardwareSensor(coordinator, row["id"], row)
    sensor.hass = flow_hass
    await sensor.async_update()
    assert sensor.available and sensor.native_value == 42
    coordinator.client.command = AsyncMock()
    await coordinator.async_command("play", "media")
    coordinator.client.command.assert_awaited_once_with("play", {})
    coordinator.async_set_update_error(UpdateFailed("Disconnected"))
    await sensor.async_update()
    assert not sensor.available and not coordinator.last_update_success
    coordinator._accept({"sensors": [row | {"value": 43}]})
    assert sensor.available and sensor.native_value == 43


@pytest.mark.asyncio
async def test_mqtt_only_start_retries_readiness_and_unsubscribes_on_unload(flow_hass, paired_entry):
    from homeassistant.components import mqtt
    from custom_components.what.coordinator import WhatCoordinator

    flow_hass.config_entries.async_update_entry(
        paired_entry, options={"mqtt_enabled": True, "direct_enabled": False, "preferred_transport": "mqtt"},
    )
    with patch("custom_components.what.coordinator.async_get_clientsession", return_value=None):
        coordinator = WhatCoordinator(flow_hass, paired_entry)
    await coordinator.async_connect()
    subscribed, unsubscribe = asyncio.Event(), Mock()

    async def connect(*args, **kwargs):
        subscribed.set()
        return unsubscribe

    with (patch.object(mqtt, "async_wait_for_mqtt_client", AsyncMock(side_effect=[False, True])) as ready,
          patch.object(mqtt, "async_subscribe", AsyncMock(side_effect=connect)) as subscribe):
        try:
            coordinator._start_route_watchers()
            watcher = coordinator._mqtt_task
            await asyncio.wait_for(subscribed.wait(), 4)
            coordinator._start_route_watchers()
            assert watcher is coordinator._mqtt_task and not watcher.done()
            assert ready.await_count == 2 and subscribe.await_count == 1
        finally:
            await coordinator.async_stop()
        assert watcher.cancelled()
        unsubscribe.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("start_offline", [False, True], ids=["online-start", "offline-start"])
async def test_platforms_reconnect_reload_and_unload(tmp_path, start_offline, caplog, unused_tcp_port, monkeypatch):
    start_with_alternate = start_offline
    root = Path(__file__).resolve().parents[2]
    shutil.copytree(root / "custom_components", tmp_path / "custom_components", ignore=shutil.ignore_patterns("__pycache__"))
    hass = HomeAssistant(str(tmp_path))
    hass.config_entries = ConfigEntries(hass, {})
    loader.async_setup(hass)
    ha_frame.async_setup(hass)
    await hass.config_entries.async_initialize()
    dr.async_setup(hass)
    await dr.async_load(hass)
    await er.async_load(hass)
    hass.auth = await auth_manager_from_config(hass, [{"type": "homeassistant"}], [])
    entry = ConfigEntry(domain="what", title="Audit PC", unique_id="audit-pc", version=1, minor_version=1,
                        data={"host": "127.0.0.1", "port": 1, "token": "a" * 64, "fingerprint": "00" * 32},
                        options={"remote_enabled": start_offline}, source="user", discovery_keys=MappingProxyType({}), subentries_data=[])
    # Only the PC is simulated; entities, registries, services and lifecycle are HA's.
    monkeypatch.syspath_prepend(str(root / "tests"))
    from test_protocol import SNAPSHOT, APP, CONNECTION, CONNECTION_CONFIG, VOICEMEETER, VM_SOLO, VM_EQ, lighting_snapshot
    from test_commands import controls
    from test_beacn import STATE
    from test_displays import DISPLAYS, DDC
    from test_icue import ICUE
    from test_icue_automation import AUTO
    from test_icue_lighting import LIGHTING
    frame = copy.deepcopy(SNAPSHOT | {
        "device_id": "audit-pc", "app": APP, "beacn": STATE, "voicemeeter": VOICEMEETER, "displays": DISPLAYS,
        "icue": ICUE, "icue_automation": AUTO | {"lighting": LIGHTING},
        "dynamic_lighting": lighting_snapshot()["dynamic_lighting"], "controls": controls(),
        "wallpaper": {"enabled": True, "running": True, "control_enabled": True, "share_path": True,
                      "installed": True, "busy": False, "cloud": False, "status": "Running",
                      "current_wallpaper": "C:/fixture/project.json"},
    })
    frame["voicemeeter"]["channels"][0]["controls"] = [
        VM_SOLO, VM_EQ, VM_SOLO | {"id": "a1", "name": "Route to A1"},
    ]
    frame["voicemeeter"]["channels"].append({
        "id": "bus_0", "name": "Speakers", "gain": 0, "muted": False, "controls": [
            VM_SOLO | {"id": "mode_normal", "name": "Bus mode: Normal", "value": True},
            VM_SOLO | {"id": "mode_composite", "name": "Bus mode: Composite"},
        ],
    })
    frame["connections"] = [dict(CONNECTION), CONNECTION | {"id": "b" * 32, "name": "Other House", "type": "mqtt"}]
    flux_readings = (
        ("flux_colour_temperature", "Colour temperature", "K", 4800),
        ("flux_relative_brightness", "Relative brightness", "%", 50),
        ("flux_unit_fade", "Unit fade", "", 0.375),
        ("flux_hue_colour_temperature", "Hue colour temperature", "K", 3050),
        ("flux_day_target", "Daytime target", "K", 6500),
        ("flux_evening_target", "Evening target", "K", 4200),
        ("flux_bedtime_target", "Bedtime target", "K", 3450),
    )
    for identifier, name, unit, value in flux_readings:
        frame["sensors"].append({
            "id": identifier, "name": name, "source": "flux", "group": "f.lux", "unit": unit,
            "kind": "number", "state_class": "measurement", "type": 0, "available": True, "value": value,
        })
    # Include IDs already supplied by the built-in app diagnostics. A PC can
    # now select these in a sensor picker without duplicating them in HA.
    monitors = (
        ("what", "app_cpu", "number", "%", 3.5, None),
        ("what", "app_memory", "number", "MiB", 118, "data_size"),
        ("what", "app_uptime", "number", "s", 120, "duration"),
        ("what", "app_logging_enabled", "binary", "", False, None),
        ("what", "app_certificate_expiry", "timestamp", "", "2027-01-01T00:00:00Z", "timestamp"),
        ("obs", "obs_connected", "binary", "", True, "connectivity"),
        ("obs", "obs_stream_active", "binary", "", True, "running"),
        ("obs", "obs_record_active", "binary", "", False, "running"),
        ("obs", "obs_scene", "text", "", "Desktop", None),
        ("obs", "obs_stream_bytes", "number", "B", 2048, "data_size"),
        ("obs", "obs_render_ms", "number", "ms", 3.25, "duration"),
        ("network", "network_internet", "binary", "", True, "connectivity"),
        ("network", "network_reachable", "binary", "", False, "connectivity"),
        ("network", "network_address", "text", "", "192.0.2.1", None),
        ("network", "network_ping_ms", "number", "ms", 12, "duration"),
        ("windows", "win_opt_windows_updates_reboot", "binary", "", True, "problem"),
    )
    for source, identifier, kind, unit, value, _ in monitors:
        frame["sensors"].append({
            "id": identifier, "name": identifier, "source": source, "group": "Monitor", "unit": unit,
            "kind": kind, "state_class": "measurement" if kind == "number" else "",
            "type": 0, "available": True, "value": value,
        })
    frame["app"]["control_enabled"] = True
    frame["announcements"] = {"enabled": True, "state": "idle", "volume": 0.7, "muted": False, "error": ""}
    frame["notifications"] = {"version": 1, "events": []}
    frame["controls"]["notifications_enabled"] = True
    custom_id = "custom_action_" + "a" * 32
    frame["custom"] = {"enabled": True, "control_enabled": True, "cloud": False,
                       "actions": [{"id": custom_id, "name": "Saved Fixture", "available": True, "local_available": True}]}
    presets = frame["icue_automation"]["controls"][0]
    for choice in presets["options"]:
        choice["name"] = "Long preset " + "x" * 240
    frame["controls"]["permissions"] = dict.fromkeys(frame["controls"]["permissions"], True)
    frame["controls"]["power"] = {"active": "a", "plans": [
        {"id": "a", "name": "Power " + "x" * 250}, {"id": "b", "name": "Power " + "x" * 250},
    ]}
    for control in frame["beacn"]["controls"]:
        if control["kind"] == "select":
            control["options"] = ["x" * 512, "x" * 511 + "y"]
            control["value"] = control["options"][0]
    hello = {"device_id": "audit-pc", "name": "Audit PC", "app_version": "0.0.1-beta.16"}
    integration = await loader.async_get_integration(hass, "what")
    await integration.async_get_component()
    from custom_components.what.api import WhatClient

    async def connect(client):
        if start_offline:
            raise ConnectionError("Fixture PC offline")
        client.commands = True
        client.ws = AsyncMock(closed=False)
        return dict(hello), copy.deepcopy(frame)

    async def receive(client):
        await asyncio.Event().wait()

    try:
        with patch.object(WhatClient, "connect", connect), patch.object(WhatClient, "receive_snapshot", receive):
            assert await async_setup_component(hass, "what", {
                "http": {"server_host": "127.0.0.1", "server_port": unused_tcp_port},
            })
            await hass.async_start()
            await hass.config_entries.async_add(entry)
            await hass.async_block_till_done()
            assert entry.state is ConfigEntryState.LOADED
            coordinator = entry.runtime_data
            if start_offline:
                assert not coordinator.last_update_success
                start_offline = False
                coordinator.hello = dict(hello)
                coordinator._accept(copy.deepcopy(frame))
                await hass.async_block_till_done()
            # Authenticated route changes update the config entry in place.
            # Reloading here would discard event deduplication and the live stream.
            configured = copy.deepcopy(frame) | {"connection_config": CONNECTION_CONFIG}
            coordinator._accept(configured)
            await hass.async_block_till_done()
            assert entry.runtime_data is coordinator
            assert entry.options["remote_enabled"] is True
            assert coordinator.configuration_is_applied()
            entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
            assert {entity.domain for entity in entities} == {"sensor", "binary_sensor", "button", "select", "text", "switch", "update", "number", "media_player", "light"}
            missing = [entity.entity_id for entity in entities if not entity.disabled and hass.states.get(entity.entity_id) is None]
            assert not missing
            identities = {entity.unique_id: entity.entity_id for entity in entities}
            modules = {key: device for device in dr.async_entries_for_config_entry(
                dr.async_get(hass), entry.entry_id
            ) for domain, key in device.identifiers if domain == "what"}
            for source, identifier, kind, unit, value, device_class in monitors:
                uid = "audit-pc_" + identifier
                selected = [entity for entity in entities if entity.unique_id == uid]
                assert len(selected) == 1, identifier
                entity = selected[0]
                assert entity.domain == ("binary_sensor" if kind == "binary" else "sensor")
                if source == "what":
                    assert entity.device_id == coordinator.parent_device_id
                else:
                    device = modules["audit-pc_module_" + source]
                    assert entity.device_id == device.id and device.via_device_id == coordinator.parent_device_id
                state = hass.states.get(entity.entity_id)
                assert state.attributes.get("device_class") == device_class, identifier
                if kind == "binary":
                    assert state.state == ("on" if value else "off")
                if kind == "text":
                    assert state.state == value
                if kind == "number":
                    assert state.attributes.get("unit_of_measurement") == unit
                    assert abs(float(state.state) - value) < 1
                if kind == "timestamp":
                    assert state.state.startswith("2027-01-01T00:00:00")
            assert "audit-pc_entity_cleanup_preview" in identities
            assert "audit-pc_entity_cleanup_remove" not in identities
            flux = next(device for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
                        if ("what", "audit-pc_module_flux") in device.identifiers)
            assert flux.name == "WHAT · Audit PC · f.lux" and flux.via_device_id == coordinator.parent_device_id
            for identifier, name, unit, value in flux_readings:
                entity_id = identities["audit-pc_" + identifier]
                record = er.async_get(hass).async_get(entity_id)
                assert record.device_id == flux.id and record.original_name == name
                state = hass.states.get(entity_id)
                assert float(state.state) == value
                assert state.attributes.get("unit_of_measurement") == (unit or None)
                # Colour temperature must stay in kelvin regardless of HA's thermal units.
                assert state.attributes.get("device_class") is None
                assert state.attributes["state_class"] == "measurement"
            connection_id = identities["audit-pc_installation_connection_" + "a" * 32]
            other_id = identities["audit-pc_installation_connection_" + "b" * 32]
            assert er.async_get(hass).async_get(connection_id).device_id == coordinator.parent_device_id
            assert hass.states.get(connection_id).state == "connected"
            assert hass.states.get(other_id).attributes["transport"] == "MQTT"
            renamed = copy.deepcopy(frame)
            renamed["connections"][0].update(name="Renamed House", status="disabled")
            coordinator._accept(renamed)
            await hass.async_block_till_done()
            assert hass.states.get(connection_id).state == "disabled"
            assert "Renamed House" in hass.states.get(connection_id).attributes["friendly_name"]
            from homeassistant.helpers.update_coordinator import UpdateFailed
            saved = identities["audit-pc_" + custom_id]
            assert hass.states.get(saved).state != "unavailable"
            from custom_components.what.const import ReadingContext
            from custom_components.what.protocol import StreamFrame
            observed = []
            key = next(iter(coordinator.readings))
            remove = coordinator.async_add_listener(lambda: observed.append(key), ReadingContext(key))
            irrelevant = coordinator.async_add_listener(lambda: observed.append("other"), ReadingContext("no-such-reading"))
            baseline = coordinator.readings
            before = coordinator.reading_counts["unavailable_readings"]
            coordinator._accept(StreamFrame(coordinator.data, baseline, baseline, set()))
            assert observed == [] and coordinator.reading_counts["unavailable_readings"] == before
            changed = {**baseline, key: {**baseline[key], "available": False, "value": None}}
            coordinator._accept(StreamFrame(coordinator.data, changed, baseline, {key}))
            assert observed == [key]
            assert coordinator.reading_counts["unavailable_readings"] == before + bool(
                baseline[key]["available"] and baseline[key]["value"] is not None)
            irrelevant()
            remove()
            coordinator._accept(copy.deepcopy(renamed))
            coordinator.async_set_update_error(UpdateFailed("Fixture connection lost"))
            await hass.async_block_till_done()
            assert hass.states.get(connection_id).state == "unavailable"
            assert hass.states.get(other_id).state == "unavailable"
            assert hass.states.get(saved).state == "unavailable"
            coordinator._accept(copy.deepcopy(frame))
            await hass.async_block_till_done()
            assert hass.states.get(connection_id).state == "connected"
            assert hass.states.get(saved).state != "unavailable"

            for identifier, expected_name in (
                ("app_cpu", "WHAT CPU usage"),
                ("wallpaper_engine_nextWallpaper", "next wallpaper"),
            ):
                entity = er.async_get(hass).async_get(identities["audit-pc_" + identifier])
                assert entity.translation_key == identifier.lower()
                assert entity.original_name == expected_name
            coordinator.client.command = AsyncMock(return_value={"ok": True})
            # A read-only or older PC starts with no control entities. Granting
            # permission registers buttons on this PC's existing f.lux device.
            from custom_components.what.protocol import FLUX_OPERATIONS
            from homeassistant.exceptions import HomeAssistantError
            assert not any("audit-pc_flux_" + op in identities for op in FLUX_OPERATIONS)
            coordinator.client.commands = True
            controls = {"extended_enabled": True, "control_enabled": True, "available": True,
                        "actions": list(FLUX_OPERATIONS)}
            coordinator._accept(copy.deepcopy(frame) | {"flux": controls})
            await hass.async_block_till_done()
            registry = er.async_get(hass)
            action_entities = {
                op: registry.async_get_entity_id("button", "what", "audit-pc_flux_" + op)
                for op in FLUX_OPERATIONS
            }
            for op, entity_id in action_entities.items():
                record = registry.async_get(entity_id)
                assert record.device_id == flux.id and record.translation_key == "flux_" + op
                identities[record.unique_id] = entity_id
                await hass.services.async_call("button", "press", {"entity_id": entity_id}, blocking=True)
                coordinator.client.command.assert_awaited_with("flux", {"operation": op})
            dimmer = action_entities["dimmer"]
            for override in ({"actions": ["cooler"]}, {"extended_enabled": False},
                             {"control_enabled": False}, {"available": False}):
                coordinator._accept(copy.deepcopy(frame) | {"flux": controls | override})
                await hass.async_block_till_done()
                assert hass.states.get(dimmer).state == "unavailable"
            coordinator._accept(copy.deepcopy(frame) | {"flux": controls})
            await hass.async_block_till_done()
            assert registry.async_get_entity_id("button", "what", "audit-pc_flux_dimmer") == dimmer
            coordinator.client.command.reset_mock()
            coordinator.client.command.side_effect = TimeoutError()
            with pytest.raises(HomeAssistantError, match="outcome unknown"):
                await hass.services.async_call("button", "press", {"entity_id": dimmer}, blocking=True)
            coordinator.client.command.assert_awaited_once_with("flux", {"operation": "dimmer"})
            coordinator.client.command.side_effect = None
            # DDC/CI can finish probing after the initial layout snapshot.
            ddc_frame = copy.deepcopy(frame)
            displays = ddc_frame["displays"]
            displays.update(control_enabled=False, ddc_enabled=True, ddc_control_enabled=True)
            monitor = displays["monitors"][0]
            monitor["ddc"] = copy.deepcopy(DDC)
            coordinator._accept(ddc_frame)
            await hass.async_block_till_done()
            ddc_ids = {}
            for feature in ("brightness", "contrast", "input"):
                domain = "select" if feature == "input" else "number"
                unique_id = f"audit-pc_windows_displays_{monitor['id']}_{feature}"
                assert unique_id not in identities
                entity_id = registry.async_get_entity_id(domain, "what", unique_id)
                assert registry.async_get(entity_id).device_id == modules["audit-pc_module_windows"].id
                identities[unique_id] = ddc_ids[feature] = entity_id
            level = hass.states.get(ddc_ids["brightness"])
            assert float(level.state) == 20 and level.attributes["unit_of_measurement"] == "%"
            assert float(hass.states.get(ddc_ids["contrast"]).state) == 60
            assert hass.states.get(ddc_ids["input"]).state == "HDMI 1"
            await hass.services.async_call(
                "number", "set_value", {"entity_id": ddc_ids["brightness"], "value": 0}, blocking=True)
            coordinator.client.command.assert_awaited_with(
                "display", {"operation": "ddc", "monitor": monitor["id"], "feature": "brightness", "value": 0}, timeout=30)
            await hass.services.async_call(
                "select", "select_option", {"entity_id": ddc_ids["input"], "option": "DisplayPort 1"}, blocking=True)
            coordinator.client.command.assert_awaited_with(
                "display", {"operation": "ddc", "monitor": monitor["id"], "feature": "input", "value": 15}, timeout=30)
            coordinator._accept(copy.deepcopy(frame))
            await hass.async_block_till_done()
            assert hass.states.get(dimmer).state == "unavailable"
            assert all(hass.states.get(entity_id).state == "unavailable" for entity_id in ddc_ids.values())
            gain = identities["audit-pc_voicemeeter_control_strip_0_gain"]
            mute = identities["audit-pc_voicemeeter_control_strip_0_mute"]
            assert float(hass.states.get(gain).state) == -8.5 and hass.states.get(mute).state == "off"
            await hass.services.async_call("number", "set_value", {"entity_id": gain, "value": -12.2}, blocking=True)
            coordinator.client.command.assert_awaited_with("voicemeeter", {"channel": "strip_0", "parameter": "gain", "value": -12.2}, timeout=12)
            await hass.services.async_call("switch", "turn_on", {"entity_id": mute}, blocking=True)
            coordinator.client.command.assert_awaited_with("voicemeeter", {"channel": "strip_0", "parameter": "mute", "value": True}, timeout=12)
            solo = identities["audit-pc_voicemeeter_control_strip_0_solo"]
            equalizer = identities["audit-pc_voicemeeter_control_strip_0_eq_low"]
            route = identities["audit-pc_voicemeeter_control_strip_0_a1"]
            assert er.async_get(hass).async_get(route).disabled_by == er.RegistryEntryDisabler.INTEGRATION
            assert hass.states.get(route) is None
            bus_mode = identities["audit-pc_voicemeeter_control_bus_0_bus_mode"]
            assert "audit-pc_voicemeeter_control_bus_0_mode_normal" not in identities
            assert hass.states.get(bus_mode).state == "Normal"
            assert hass.states.get(bus_mode).attributes["options"] == ["Normal", "Composite"]
            await hass.services.async_call("select", "select_option",
                                           {"entity_id": bus_mode, "option": "Composite"}, blocking=True)
            coordinator.client.command.assert_awaited_with("voicemeeter", {"channel": "bus_0", "parameter": "mode_composite", "value": True}, timeout=12)
            assert hass.states.get(solo).state == "off"
            eq_state = hass.states.get(equalizer)
            assert float(eq_state.state) == 2.5
            assert (eq_state.attributes["min"], eq_state.attributes["max"], eq_state.attributes["step"],
                    eq_state.attributes["unit_of_measurement"]) == (-12, 12, 0.1, "dB")
            await hass.services.async_call("switch", "turn_on", {"entity_id": solo}, blocking=True)
            coordinator.client.command.assert_awaited_with("voicemeeter", {"channel": "strip_0", "parameter": "solo", "value": True}, timeout=12)
            await hass.services.async_call("number", "set_value", {"entity_id": equalizer, "value": -3.0}, blocking=True)
            coordinator.client.command.assert_awaited_with("voicemeeter", {"channel": "strip_0", "parameter": "eq_low", "value": -3.0}, timeout=12)
            # An external mixer change is authoritative. Removing one capability
            # leaves its entity unavailable without disturbing the rest.
            changed = copy.deepcopy(frame)
            changed["voicemeeter"]["channels"][0].update(name="Headset", controls=[VM_SOLO | {"value": True}])
            coordinator._accept(changed)
            await hass.async_block_till_done()
            assert hass.states.get(solo).state == "on"
            assert "Headset Solo" in hass.states.get(solo).attributes["friendly_name"]
            assert hass.states.get(equalizer).state == "unavailable"
            revoked = copy.deepcopy(frame)
            revoked["voicemeeter"].update(control_enabled=False, channels=[])
            coordinator._accept(revoked)
            await hass.async_block_till_done()
            assert hass.states.get(gain).state == hass.states.get(mute).state == "unavailable"
            assert hass.states.get(equalizer).state == hass.states.get(solo).state == "unavailable"
            coordinator._accept(copy.deepcopy(frame))
            await hass.async_block_till_done()
            assert hass.states.get(mute).state == "off"
            button = identities["audit-pc_" + custom_id]
            await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
            coordinator.client.command.assert_awaited_with("custom_action", {"id": custom_id}, timeout=65)
            parent = dr.async_get(hass).async_get(coordinator.parent_device_id)
            await hass.services.async_call("what", "speak", {"device_id": [parent.id], "message": "Fixture"}, blocking=True)
            coordinator.client.command.assert_awaited_with("speak", {"message": "Fixture"}, timeout=15)
            from custom_components.what.announcements import SPEECH_SCHEMA
            import voluptuous as vol
            for invalid in (None, True, float("nan"), float("inf"), -1, 3):
                with pytest.raises(vol.Invalid):
                    SPEECH_SCHEMA({"device_id": [parent.id], "message": "Fixture", "rate": invalid})
            player = identities["audit-pc_windows_announcements"]
            await hass.services.async_call("media_player", "volume_set", {"entity_id": player, "volume_level": 0.25}, blocking=True)
            coordinator.client.command.assert_awaited_with("audio_control", {"operation": "volume", "value": 0.25}, timeout=15)

            # TTS/media-source results can be relative HA URLs. The same player
            # must use an external HTTPS URL after a remote transport handover.
            hass.config.internal_url = f"http://127.0.0.1:{unused_tcp_port}"
            hass.config.external_url = "https://ha.example.test"
            for transport, base in (("local", hass.config.internal_url),
                                    ("remote", hass.config.external_url),
                                    ("mqtt", hass.config.external_url)):
                coordinator.transport = transport
                await hass.services.async_call("media_player", "play_media", {
                    "entity_id": player, "media_content_type": "music",
                    "media_content_id": "/api/tts_proxy/what-fixture.wav",
                }, blocking=True)
                sent = coordinator.client.command.await_args
                assert sent.args[0] == "play_audio"
                assert sent.args[1]["url"].startswith(base + "/api/tts_proxy/what-fixture.wav")
            coordinator.transport = "local"

            # A transport replacement can deliver the same event frame again.
            # Fire each action once, and do not replay it on integration reload.
            from homeassistant.core import callback
            received = []
            @callback
            def receive_action(event):
                received.append(event.data)
            unsubscribe = hass.bus.async_listen("what_notification_action", receive_action)
            import time
            action_frame = copy.deepcopy(frame)
            action_frame["notifications"]["events"] = [{"id": "b" * 32, "notification_id": "fixture",
                "action": "confirm", "reply": "yes", "created": time.time()}]
            coordinator._accept(action_frame)
            coordinator._accept(copy.deepcopy(action_frame))
            await hass.async_block_till_done()
            assert len(received) == 1 and received[0]["reply"] == "yes"
            assert received[0]["device_id"] == parent.id
            unsubscribe()
            coordinator = entry.runtime_data
            coordinator.hello = dict(hello, app_version="0.0.1-beta.17")
            coordinator._accept(copy.deepcopy(frame))
            devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
            assert all(device.sw_version == "0.0.1-beta.17" for device in devices
                       if any(identifier == "audit-pc" or identifier.startswith("audit-pc_module_")
                              for domain, identifier in device.identifiers))
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
            assert entry.state is ConfigEntryState.LOADED
            assert coordinator._task is None and coordinator._probe_task is None
            assert not [record for record in caplog.records if record.levelno >= 40 and "Error adding entity" in record.message]
            assert identities == {entity.unique_id: entity.entity_id for entity in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)}
            last_seen = identities["audit-pc_app_last_seen"]
            if not start_with_alternate:
                entry.runtime_data._accept(copy.deepcopy(frame) | {
                    "connection_config": CONNECTION_CONFIG | {"remote_enabled": False, "revision": "f" * 32},
                })
                await hass.async_block_till_done()
                assert not entry.options["remote_enabled"] and not entry.options["mqtt_enabled"]
            previous = hass.states.get(last_seen).state
            assert previous not in ("unknown", "unavailable")
            start_offline = True
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
            assert hass.states.get(last_seen).state == previous
            coordinator = entry.runtime_data
            assert not coordinator.last_update_success
            if not start_with_alternate:
                start_offline = False
                async with asyncio.timeout(6):
                    while not coordinator.last_update_success:
                        await asyncio.sleep(.05)
                assert hass.states.get(last_seen).state not in ("unavailable", "unknown")
            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()
            assert coordinator._task is None and coordinator._probe_task is None
    finally:
        await hass.async_stop()
