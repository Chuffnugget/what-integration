"""Percentage entity precision, independent of sensor provider."""
import importlib
import sys
import types
import pytest
import test_protocol


@pytest.fixture
def sensor(monkeypatch):
    class Base:
        def __init__(self, coordinator, identifier, name):
            self.coordinator = coordinator
    class Sensor:
        pass
    class RestoreSensor(Sensor):
        pass
    classes = types.SimpleNamespace(**{name: name.lower() for name in (
        "TEMPERATURE", "TEMPERATURE_DELTA", "VOLTAGE", "CURRENT", "POWER", "FREQUENCY", "DATA_SIZE",
        "DATA_RATE", "DURATION", "TIMESTAMP", "ENUM", "SIGNAL_STRENGTH", "DISTANCE")})
    for name, values in {
        "homeassistant": {}, "homeassistant.components": {},
        "homeassistant.components.sensor": {"SensorDeviceClass": classes, "SensorEntity": Sensor,
                                            "RestoreSensor": RestoreSensor, "SensorStateClass": str},
        "homeassistant.const": {"EntityCategory": types.SimpleNamespace(DIAGNOSTIC="diagnostic")},
        "homeassistant.core": {"callback": lambda fn: fn},
        "what_under_test.entity": {"WhatEntity": Base},
    }.items():
        module = types.ModuleType(name)
        module.__dict__.update(values)
        monkeypatch.setitem(sys.modules, name, module)
    name = "what_under_test.sensor"
    monkeypatch.delitem(sys.modules, name, raising=False)
    module = importlib.import_module(name)
    yield module
    sys.modules.pop(name, None)


@pytest.mark.parametrize("transport", ["api", "mqtt"])
def test_all_windows_statistics_choices_reach_sensor_on_snapshot_and_delta(sensor, transport):
    from what_under_test.mqtt_transport import encode, decode
    from what_under_test.api import encode_payload
    from what_under_test.protocol import StreamState, decode_json

    stream = StreamState(metadata_deltas=True)
    classes = ("", "measurement", "total", "total_increasing")
    keys = [f"custom_{i:032x}" for i in range(len(classes))]
    for sequence in (1, 2):
        rows = [dict(test_protocol.SNAPSHOT["sensors"][0], id=key, source="custom", unit="kWh",
                     type=0, state_class=cls, value=i+10*sequence)
                for i, (key, cls) in enumerate(zip(keys, classes))]
        wire = dict(test_protocol.SNAPSHOT, sequence=sequence, sensors=rows)
        if sequence == 1:
            wire.update(selected_sensor_ids=keys)
        else:
            wire.update(type="delta", base_sequence=1, removed=[])
        if transport == "mqtt":
            _, wire = decode("test", "pc", encode("test", "pc", "e", "s", sequence, wire))
        else:
            wire = decode_json(encode_payload(wire))
        incoming = stream.accept(wire, "pc-1", True)
        assert set(incoming.readings) == set(incoming["selected_sensor_ids"]) == set(keys)
        coordinator = types.SimpleNamespace(readings=incoming.readings)
        for i, key in enumerate(keys):
            entity = sensor.HardwareSensor(coordinator, key, incoming.readings[key])
            assert entity.native_value == i+10*sequence
            assert entity._attr_state_class == (classes[i] or None)


@pytest.mark.parametrize("source", ["windows", "hwinfo", "icue", "nvidia"])
@pytest.mark.parametrize(
    "value, expected",
    [(44.903315, 44.9), (12.3456, 12.35), (0, 0), (100, 100), (99.9999, 100), (None, None)],
)
def test_percentage_precision(sensor, source, value, expected):
    row = {
        "source": source,
        "group": "Usage",
        "name": "Load",
        "unit": "%",
        "kind": "number",
        "value": value,
    }
    coordinator = types.SimpleNamespace(readings={"load": row})
    entity = sensor.HardwareSensor(coordinator, "load", row)
    assert entity.native_value == expected
    assert entity._attr_suggested_display_precision == 2
    assert row["value"] == value  # Shared incoming data remains unchanged.


@pytest.mark.parametrize(
    "unit, kind, value",
    [("V", "number", 1.123456), ("", "number", 3.141592), ("%", "text", "44.903315%")],
)
def test_other_values_unchanged(sensor, unit, kind, value):
    row = {
        "source": "hwinfo",
        "group": "Fixture",
        "name": "Reading",
        "unit": unit,
        "kind": kind,
        "value": value,
    }
    entity = sensor.HardwareSensor(types.SimpleNamespace(readings={"reading": row}), "reading", row)
    assert entity.native_value == value
    assert not hasattr(entity, "_attr_suggested_display_precision")


@pytest.mark.parametrize(("kind", "unit", "value", "replacement"), [
    ("timestamp", "", "2026-01-01T00:00:00Z", {"kind": "binary", "value": True}),
    ("number", "%", 32, {"kind": "text", "value": "running"}),
    ("number", "%", 32, {"unit": "W", "value": 50}),
    ("number", "%", 32, {"available": False}),
])
def test_sensor_does_not_format_a_replacement_reading(sensor, kind, unit, value, replacement):
    row = dict(source="custom", group="Fixture", name="Reading", available=True,
               kind=kind, unit=unit, value=value)
    coordinator = types.SimpleNamespace(readings={"reading": row})
    entity = sensor.HardwareSensor(coordinator, "reading", row)
    original = entity.native_value
    coordinator.readings["reading"] = row | replacement
    assert entity.native_value is None
    coordinator.readings["reading"] = row
    assert entity.native_value == original


def test_binary_sensor_does_not_reuse_replacement_value(sensor, monkeypatch):
    binary = types.ModuleType("homeassistant.components.binary_sensor")
    binary.BinarySensorEntity = type("BinarySensorEntity", (), {})
    binary.BinarySensorDeviceClass = types.SimpleNamespace(CONNECTIVITY="connectivity", PROBLEM="problem")
    monkeypatch.setitem(sys.modules, binary.__name__, binary)
    module_name = "what_under_test.binary_sensor"
    monkeypatch.delitem(sys.modules, module_name, raising=False)
    try:
        platform = importlib.import_module(module_name)
        row = dict(group="Fixture", name="Reading", available=True, kind="binary", value=False)
        coordinator = types.SimpleNamespace(readings={"reading": row})
        entity = platform.WindowsBinarySensor(coordinator, "reading", row)
        assert entity.is_on is False
        coordinator.readings["reading"] = row | {"kind": "number", "value": 7}
        assert entity.is_on is None
        coordinator.readings["reading"] = row | {"available": False}
        assert entity.is_on is None
        coordinator.readings["reading"] = row | {"value": True}
        assert entity.is_on is True
    finally:
        sys.modules.pop(module_name, None)


def test_display_arrangement_privacy_and_readback(sensor):
    from test_displays import DISPLAYS
    import copy
    coordinator = types.SimpleNamespace(
        data={"displays": copy.deepcopy(DISPLAYS) | {"layout_editor": True}},
        last_update_success=True,
    )
    entity = sensor.DisplayArrangement(coordinator)
    assert entity.available and entity.native_value == 2
    assert entity.extra_state_attributes["monitors"][1]["x"] == 1920
    coordinator.data["displays"]["control_enabled"] = False
    assert entity.available and not entity.extra_state_attributes["control_enabled"]
    coordinator.data["displays"]["enabled"] = False
    assert not entity.available and entity.extra_state_attributes["monitors"] == []
    coordinator.last_update_success = False
    assert not entity.available


@pytest.mark.parametrize(
    "host,scope",
    [("127.0.0.1", "Localhost"), ("::1", "Localhost"), ("192.168.1.2", "LAN"), ("pc.example", "Hostname (network scope unknown)")],
)
def test_pc_connection_diagnostics(sensor, host, scope, monkeypatch):
    from what_under_test import connection_info as info
    monkeypatch.setattr(info.time, "monotonic", lambda: 160)
    c = types.SimpleNamespace(last_update_success=True, transport="local", connection_started=100, connected_since=None,
        entry=types.SimpleNamespace(data={"host": host}, options={}),
        readings={"a": {"available": True, "value": 0}, "b": {"available": False, "value": None}},
        data={"beacn": {"controls": [{"available": False}]}})
    c.reading_counts = {"published_entities": 2, "unavailable_readings": 1, "beacn_unavailable_controls": 1}
    uptime = sensor.ConnectionDiagnostic(c, "connection_uptime", "Connection uptime")
    transport = sensor.ConnectionDiagnostic(c, "connection_transport", "Connection transport")
    assert uptime.native_value == 60
    assert transport.native_value == "Direct TLS WebSocket"
    assert transport.extra_state_attributes == {"endpoint_scope": scope}
    assert info.connection_info(c)["published_entities"] == 2
    assert info.connection_info(c)["unavailable_readings"] == 1
    assert info.connection_info(c)["beacn_unavailable_controls"] == 1
    c.transport = "mqtt"
    assert transport.native_value == "MQTT"
    assert transport.extra_state_attributes == {"endpoint_scope": "Unknown"}
    c.entry.options["remote_enabled"] = True
    assert info.connection_info(c)["connection_mode"] == "Remote enabled"
    c.last_update_success = False
    assert uptime.available and uptime.native_value == 0
    assert transport.available and transport.native_value == "Disconnected"
    assert not sensor.ConnectionDiagnostic(c, "published_entities", "Published readings").available


def test_active_connection_mode_tracks_route_not_configuration(sensor):
    from what_under_test.connection_info import connection_info
    from types import SimpleNamespace
    c = SimpleNamespace(last_update_success=True, transport="local", readings={}, data={}, reading_counts={},
                        entry=SimpleNamespace(
                            data={"host": "192.168.1.20"},
                            options={"remote_enabled": True},
                        ))
    entity = sensor.ConnectionDiagnostic(c, "connection_active_mode", "Active connection mode")
    assert entity.native_value == "Local"
    assert connection_info(c)["connection_mode"] == "Remote enabled"
    c.transport = "remote"
    assert entity.native_value == "Remote"
    c.transport = "mqtt"
    assert entity.native_value == "Unknown"
    c.transport = "local"
    for host, expected in (("localhost", "Local"), ("::1", "Local"), ("8.8.8.8", "Online"), ("my-pc", "Unknown")):
        c.entry.data["host"] = host
        assert entity.native_value == expected
    c.last_update_success = False
    assert entity.available and entity.native_value == "Disconnected"



def test_cleanup_status_exposes_preview_and_zero_result(sensor):
    maintenance = types.SimpleNamespace(state={"status": "Review required", "count": 1, "entities": ["sensor.old"]})
    entity = sensor.CleanupStatus(types.SimpleNamespace(entity_maintenance=maintenance))
    assert entity.native_value == "Review required"
    assert entity.extra_state_attributes == {"count": 1, "entities": ["sensor.old"]}
    maintenance.state = {"status": "Nothing to remove", "count": 0, "entities": []}
    assert entity.native_value == "Nothing to remove"
    assert entity.extra_state_attributes["count"] == 0


@pytest.fixture
def installation_sensor(sensor, monkeypatch):
    name = "what_under_test.installation_sensor"
    monkeypatch.delitem(sys.modules, name, raising=False)
    yield importlib.import_module(name)
    sys.modules.pop(name, None)


def test_named_installation_state_rename_and_disconnection(installation_sensor):
    from test_protocol import CONNECTION
    rows = {CONNECTION["id"]: dict(CONNECTION)}
    c = types.SimpleNamespace(installation_connections=rows, last_update_success=True)
    entity = installation_sensor.InstallationConnection(c, CONNECTION["id"])
    assert entity.name == "Connection - Main House"
    assert entity.available and entity.native_value == "connected"
    attrs = entity.extra_state_attributes
    assert attrs["transport"] == "Home Assistant API" and attrs["sharing_scope"] == "local"
    assert attrs["last_reply"] == "2023-11-14T22:13:25+00:00"
    rows[CONNECTION["id"]]["name"] = "Renamed House"
    assert entity.name == "Connection - Renamed House"
    rows[CONNECTION["id"]]["status"] = "disabled"
    assert entity.available and entity.native_value == "disabled"
    c.last_update_success = False
    assert not entity.available and entity.extra_state_attributes is None
    c.last_update_success = True
    rows.clear()
    assert not entity.available and entity.native_value is None
    assert entity.name == "Connection - Renamed House"


def test_named_installation_discovery_adds_only_new_ids(installation_sensor):
    from test_protocol import CONNECTION
    listeners, added, unloads = [], [], []
    c = types.SimpleNamespace(installation_connections={CONNECTION["id"]: CONNECTION},
        async_add_listener=lambda listener: (listeners.append(listener) or (lambda: None)))
    entry = types.SimpleNamespace(runtime_data=c, async_on_unload=unloads.append)
    installation_sensor.async_setup_installation_sensors(entry, added.extend)
    assert len(added) == 1 and len(unloads) == 1
    listeners[0]()
    assert len(added) == 1
    c.installation_connections["b" * 32] = CONNECTION | {"id": "b" * 32, "name": "Other House"}
    listeners[0]()
    assert len(added) == 2
    del c.installation_connections[CONNECTION["id"]]
    listeners[0]()
    assert len(added) == 2  # Registry IDs and history survive temporary absence.


def test_coretemp_margin_is_not_an_absolute_temperature(sensor):
    row = {"source": "coretemp", "group": "CPU 1", "name": "Distance to TjMax",
           "unit": "°C", "kind": "number", "value": 20}
    margin = sensor.HardwareSensor(types.SimpleNamespace(), "coretemp_cpu_0_core_0_distance_to_tjmax", row)
    temperature = sensor.HardwareSensor(types.SimpleNamespace(), "coretemp_cpu_0_core_0_temperature", row)
    assert margin._attr_device_class == "temperature_delta"
    assert margin._attr_native_unit_of_measurement == "°C"
    assert temperature._attr_device_class == "temperature"


@pytest.mark.parametrize("name,metadata,expected", [
    ("CPU headroom", {"temperature_delta": True}, "temperature_delta"),
    ("Core 0 Distance to TjMAX", {}, "temperature_delta"),
    ("Core 0 Distance to TjMAX", {"temperature_delta": False}, "temperature"),
    ("CPU Package", {}, "temperature"),
])
def test_hwinfo_thermal_headroom(sensor, name, metadata, expected):
    row = {"source": "hwinfo", "group": "CPU", "name": name, "unit": "°C",
           "kind": "number", "value": 20, **metadata}
    entity = sensor.HardwareSensor(types.SimpleNamespace(), "reading", row)
    assert entity._attr_device_class == expected


@pytest.mark.parametrize("unit,device_class,value", [("dBm", "signal_strength", -64), ("m", "distance", 12.5)])
def test_optional_windows_units(sensor, unit, device_class, value):
    row = {"source": "windows", "group": "Optional", "name": "Reading", "unit": unit,
           "kind": "number", "value": value, "state_class": "measurement"}
    entity = sensor.HardwareSensor(types.SimpleNamespace(readings={"optional": row}), "optional", row)
    assert entity._attr_device_class == device_class
    assert entity._attr_native_unit_of_measurement == unit
    assert entity.native_value == value
    assert entity._attr_state_class == "measurement"
