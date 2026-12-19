"""Run with pytest; no Home Assistant installation needed for protocol tests."""
import asyncio
import base64
import copy
import importlib.util
from io import BytesIO
from pathlib import Path
import sys
import threading
import types

import pytest
from PIL import Image

PACKAGE = Path(__file__).resolve().parents[1] / 'custom_components/what'
if 'what_under_test' not in sys.modules:
    package = types.ModuleType('what_under_test')
    package.__path__ = [str(PACKAGE)]
    sys.modules[package.__name__] = package
from what_under_test.protocol import FLUX_OPERATIONS, ProtocolError, fingerprint_bytes, validate_message


def test_flux_capabilities_filter_future_actions():
    flux = {"extended_enabled": True, "control_enabled": True, "available": True,
            "actions": [*FLUX_OPERATIONS, "new_action"]}
    assert validate_message(SNAPSHOT | {"flux": flux}, "snapshot")["flux"]["actions"] == list(FLUX_OPERATIONS)
    assert "flux" not in validate_message(SNAPSHOT.copy(), "snapshot")


@pytest.mark.parametrize("change", [
    {"control_enabled": 1}, {"extended_enabled": "true"}, {"available": None}, {"actions": "warmer"},
    {"actions": [None]}, {"actions": ["warmer", "warmer"]}, {"actions": ["x" * 65]},
    {"actions": [f"action_{n}" for n in range(33)]},
])
def test_flux_rejects_invalid_capabilities(change):
    flux = {"extended_enabled": True, "control_enabled": True, "available": True, "actions": []}
    with pytest.raises(ProtocolError, match="f.lux"):
        validate_message(SNAPSHOT | {"flux": flux | change}, "snapshot")

SNAPSHOT = {'type': 'snapshot', 'protocol': 2, 'device_id': 'pc-1', 'healthy': True, 'hwinfo_enabled': True, 'windows_healthy': True,
            'status': 'Connected', 'sample_time': 1700000000, 'sample_age': 1, 'publish_seconds': 5, 'license': 'pro',
            'sensors': [{
                'id': '1_0_1',
                'group': 'CPU',
                'name': 'Package',
                'unit': '°C',
                'type': 1,
                'value': 55.5,
                'source': 'hwinfo',
                'kind': 'number',
                'available': True,
                'state_class': 'measurement',
            }]}

def test_valid_snapshot():
    assert validate_message(copy.deepcopy(SNAPSHOT), 'snapshot', 'pc-1')['healthy']


@pytest.mark.parametrize("size", [1, 128, 129, 512])
def test_profile_reading_ids_round_trip_across_deltas(size):
    from what_under_test.protocol import StreamState

    key = "x" * size
    frame = copy.deepcopy(SNAPSHOT) | {"sequence": 1, "selected_sensor_ids": [key]}
    frame["sensors"][0]["id"] = key
    stream = StreamState(metadata_deltas=True)
    baseline = stream.accept(frame, "pc-1", True)
    assert list(baseline.readings) == [key]
    removed = stream.accept(SNAPSHOT | {"type": "delta", "sequence": 2, "base_sequence": 1,
                                        "sensors": [], "removed": [key]}, "pc-1", True)
    assert not removed.readings
    assert removed["selected_sensor_ids"] == [key]


@pytest.mark.parametrize("size", [0, 513])
def test_profile_reading_ids_have_one_bound(size):
    from what_under_test.protocol import StreamState

    invalid = "x" * size
    with pytest.raises(ProtocolError):
        validate_message(copy.deepcopy(SNAPSHOT) | {"selected_sensor_ids": [invalid]}, "snapshot")
    frame = copy.deepcopy(SNAPSHOT)
    frame["sensors"][0]["id"] = invalid
    with pytest.raises(ProtocolError):
        validate_message(frame, "snapshot")
    stream = StreamState(metadata_deltas=True)
    stream.accept(copy.deepcopy(SNAPSHOT) | {"sequence": 1}, "pc-1", True)
    with pytest.raises(ProtocolError):
        stream.accept(SNAPSHOT | {"type": "delta", "sequence": 2, "base_sequence": 1,
                                  "sensors": [], "removed": [invalid]}, "pc-1", True)
    assert stream.sequence == 1


VOICEMEETER = {"enabled": True, "connected": True, "control_enabled": True, "cloud": False,
               "edition": "Banana", "version": "2.1.2.2",
               "channels": [{"id": "strip_0", "name": "Microphone", "gain": -8.5, "muted": False}]}

VM_SOLO = {"id": "solo", "name": "Solo", "type": "switch", "value": False}
VM_EQ = {"id": "eq_low", "name": "Low EQ", "type": "number", "value": 2.5,
         "min": -12, "max": 12, "step": 0.1, "unit": "dB"}


def test_voicemeeter_discovery_handles_legacy_future_and_private_mixers():
    from what_under_test.voicemeeter_protocol import index_controls
    mixer = copy.deepcopy(VOICEMEETER)
    assert set(index_controls(mixer)) == {("strip_0", "gain"), ("strip_0", "mute")}
    channel = mixer["channels"][0]
    channel["controls"] = [VM_SOLO, VM_EQ, {"type": "future_control", "id": "future"}]
    validate_message(copy.deepcopy(SNAPSHOT) | {"voicemeeter": mixer}, "snapshot")
    index = index_controls(mixer)
    assert index["strip_0", "eq_low"] == ("Microphone", VM_EQ)
    assert ("strip_0", "future") not in index
    for permission in ("enabled", "connected", "control_enabled"):
        assert index_controls(mixer | {permission: False}) == {}


@pytest.mark.parametrize("controls", [
    {}, [VM_SOLO] * 129, [None], [VM_SOLO, VM_SOLO], [VM_SOLO | {"id": "gain"}],
    [VM_SOLO | {"id": "mute"}], [VM_SOLO | {"id": "strip[0].solo"}], [VM_SOLO | {"name": ""}],
    [VM_SOLO | {"value": 1}], [VM_EQ | {"step": 0}], [VM_EQ | {"min": 14}],
    [VM_EQ | {"value": 13}], [VM_EQ | {"value": True}], [VM_EQ | {"unit": []}],
    [VM_EQ | {"max": float("inf")}], [VM_EQ | {"value": float("nan")}],
])
def test_voicemeeter_invalid_capabilities(controls):
    mixer = copy.deepcopy(VOICEMEETER)
    mixer["channels"][0]["controls"] = controls
    with pytest.raises(ProtocolError):
        validate_message(copy.deepcopy(SNAPSHOT) | {"voicemeeter": mixer}, "snapshot")


def test_voicemeeter_snapshot_and_disabled_mixer():
    frame = copy.deepcopy(SNAPSHOT)
    frame["sensors"][0].update(source="voicemeeter", id="voicemeeter_strip_0_gain", unit="dB", value=-8.5)
    frame["voicemeeter"] = copy.deepcopy(VOICEMEETER)
    assert validate_message(frame, "snapshot")["sensors"][0]["source"] == "voicemeeter"
    frame["voicemeeter"].update(enabled=False, connected=False, control_enabled=False, channels=[])
    assert not validate_message(frame, "snapshot")["voicemeeter"]["channels"]
    frame["voicemeeter"] = dict.fromkeys(("enabled", "connected", "control_enabled", "cloud"), False)
    validate_message(frame, "snapshot")


@pytest.mark.parametrize("field,value", [("id", "strip_8"), ("id", "bus_-1"), ("gain", False),
                                         ("gain", float("nan")), ("gain", 13), ("muted", 1)])
def test_voicemeeter_malformed_channel(field, value):
    mixer = copy.deepcopy(VOICEMEETER)
    mixer["channels"][0][field] = value
    with pytest.raises(ProtocolError):
        validate_message(copy.deepcopy(SNAPSHOT) | {"voicemeeter": mixer}, "snapshot")

@pytest.mark.parametrize(
    'field,value',
    [('protocol', 1), ('protocol', True), ('device_id', 'other'), ('healthy', 1), ('sample_age', float('nan')), ('publish_seconds', 0), ('publish_seconds', 301), ('license', 7)],
)
def test_invalid_envelopes(field, value):
    data = copy.deepcopy(SNAPSHOT)
    data[field] = value
    with pytest.raises(ProtocolError):
        validate_message(data, 'snapshot', 'pc-1')

@pytest.mark.parametrize('value', [float('nan'), float('inf'), '55', True])
def test_invalid_readings(value):
    data = copy.deepcopy(SNAPSHOT)
    data['sensors'][0]['value'] = value
    with pytest.raises(ProtocolError):
        validate_message(data, 'snapshot')

def test_unknown_licence_is_reported_as_unknown():
    data = copy.deepcopy(SNAPSHOT)
    data['license'] = 'paid'
    assert validate_message(data, 'snapshot', 'pc-1')['license'] == 'unknown'

def test_null_and_missing_sensors():
    data = copy.deepcopy(SNAPSHOT)
    data['sensors'][0]['value'] = None
    data['sensors'][0]['available'] = False
    assert validate_message(data, 'snapshot')['sensors'][0]['value'] is None
    data['sensors'] = []
    data['healthy'] = False
    assert not validate_message(data, 'snapshot')['healthy']

def test_duplicates_rejected():
    data = copy.deepcopy(SNAPSHOT)
    data['sensors']*=2
    with pytest.raises(ProtocolError):
        validate_message(data, 'snapshot')

def test_fingerprints():
    assert fingerprint_bytes(':'.join(['AB'] * 32)) == bytes.fromhex('ab' * 32)
    for value in ['', 'aa' * 31, 'zz' * 32, 'aa' * 33]:
        with pytest.raises(ValueError):
            fingerprint_bytes(value)


@pytest.mark.parametrize(
    "kind,value",
    [("text", "Windows 11"), ("text", ""), ("binary", False), ("binary", True), ("timestamp", "2026-09-07T10:20:30Z")],
)
def test_typed_windows_readings_survive_hwinfo_failure(kind, value):
    data = copy.deepcopy(SNAPSHOT)
    data.update(healthy=False, hwinfo_enabled=False)
    data["sensors"][0].update(source="windows", kind=kind, value=value, unit="", state_class="")
    assert validate_message(data, "snapshot")["sensors"][0]["value"] == value


@pytest.mark.parametrize("changes", [
    {"kind": "binary", "value": 1, "unit": "", "state_class": ""},
    {"kind": "text", "value": "x" * 256, "unit": "", "state_class": ""},
    {"kind": "timestamp", "value": "2026-09-07T10:20:30", "unit": "", "state_class": ""},
    {"kind": "timestamp", "value": "not a date", "unit": "", "state_class": ""},
    {"available": False, "value": 12}, {"available": True, "value": None},
    {"kind": "text", "value": "55"},
])
def test_invalid_typed_readings(changes):
    data = copy.deepcopy(SNAPSHOT)
    data["sensors"][0].update(changes)
    with pytest.raises(ProtocolError):
        validate_message(data, "snapshot")


# One-pixel greyscale JPEG.
COVER = (
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHB"
    "wgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAABAAAAAAAAAAAA"
    "AAAAAAAAAP/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AP//Z"
)


def album_row(**overrides):
    return SNAPSHOT["sensors"][0] | {
        "id": "win_media_album_art", "source": "windows", "kind": "image",
        "unit": "", "state_class": "", "value": COVER,
    } | overrides


MARKERS_ONLY = base64.b64encode(bytes.fromhex("ffd8ffdaffd9")).decode()


@pytest.mark.parametrize("changes", [
    {"value": v} for v in ("not base64!", "A", "", None, 123, "AAAA", COVER[:-4],
                           MARKERS_ONLY, "A" * (128 * 1024 + 4))
] + [{"kind": "text"}, {"source": "custom"}, {"unit": "K"}, {"available": False},
     {"name": ""}, {"name": "  "}, {"name": "x" * 513}, {"group": None}, {"group": "x" * 513},
     {"type": "0"}, {"type": True}, {"state_class": "measurement"}])
def test_bad_art_clears_previous_cover_but_keeps_other_readings(changes):
    from what_under_test.protocol import StreamState

    snapshot = copy.deepcopy(SNAPSHOT)
    snapshot["sensors"].append(album_row(**changes))
    assert validate_message(snapshot, "snapshot")["sensors"] == SNAPSHOT["sensors"]

    stream = StreamState()
    first = copy.deepcopy(SNAPSHOT) | {"sequence": 1}
    first["sensors"].append(album_row())
    assert stream.accept(first, "pc-1", True).readings["win_media_album_art"]["value"] == COVER
    next_frame = copy.deepcopy(SNAPSHOT) | {
        "type": "delta", "sequence": 2, "base_sequence": 1, "removed": [],
    }
    next_frame["sensors"][0]["value"] = 42
    next_frame["sensors"].append(album_row(**changes))
    result = stream.accept(next_frame, "pc-1", True)
    assert list(result.readings) == ["1_0_1"]
    assert result.readings["1_0_1"]["value"] == 42
    assert "win_media_album_art" in result.changed_ids
    recovery = copy.deepcopy(SNAPSHOT) | {
        "type": "delta", "sequence": 3, "base_sequence": 2, "removed": [], "sensors": [album_row()]}
    restored = stream.accept(recovery, "pc-1", True)
    assert restored.readings["win_media_album_art"]["value"] == COVER
    assert restored.readings["1_0_1"]["value"] == 42


def test_cover_must_decode_within_the_encoder_dimensions():
    from what_under_test.protocol import decode_album_art

    for size, fmt, valid in [((512, 512), "JPEG", True), ((513, 1), "JPEG", False),
                             ((1, 513), "JPEG", False), ((8, 8), "PNG", False)]:
        buffer = BytesIO()
        Image.new("RGB", size).save(buffer, format=fmt)
        raw = buffer.getvalue()
        assert decode_album_art(base64.b64encode(raw).decode()) == (raw if valid else None)
    assert decode_album_art(MARKERS_ONLY) is None


@pytest.mark.parametrize("deltas", [False, True])
def test_cover_checked_off_loop_once_and_discarded_on_removal(monkeypatch, deltas):
    from what_under_test import protocol

    calls = []
    original = protocol.decode_album_art

    def checked(value):
        calls.append(threading.get_ident())
        return original(value)

    monkeypatch.setattr(protocol, "decode_album_art", checked)

    async def exercise():
        stream = protocol.StreamState()
        for sequence, row in enumerate([album_row(), album_row(), album_row(group=None),
                                        album_row(), None, album_row(value=MARKERS_ONLY),
                                        album_row()], 1):
            frame = copy.deepcopy(SNAPSHOT) | {"sequence": sequence}
            if row:
                frame["sensors"].append(row)
            if sequence > 1 and deltas:
                frame.update(type="delta", base_sequence=sequence - 1,
                             removed=[] if row else ["win_media_album_art"])
            result = await stream.async_accept(frame, "pc-1", deltas)
            assert result["sensors"][0]["id"] == "1_0_1"
            if sequence in (3, 5, 6):
                assert len(result["sensors"]) == 1
                assert stream._cover is None
            else:
                assert protocol.album_art_bytes(result["sensors"][-1]) == base64.b64decode(COVER)

    asyncio.run(exercise())
    assert len(calls) == 4
    assert threading.get_ident() not in calls


def test_duplicate_art_ids_and_invalid_ordinary_readings_still_reject_the_frame():
    for rows in ([album_row(), album_row(name="")], [SNAPSHOT["sensors"][0] | {"group": None}]):
        with pytest.raises(ProtocolError):
            validate_message(SNAPSHOT | {"sensors": rows}, "snapshot")


def test_only_windows_album_art_can_use_image_kind():
    data = SNAPSHOT | {"sensors": [album_row(id="another"), album_row(available=False, value=None)]}
    assert validate_message(data, "snapshot")["sensors"] == [album_row(available=False, value=None)]


def test_image_values_above_the_producer_cap_are_accepted():
    # Two JPEG comment segments keep the fixture valid while testing headroom.
    image = base64.b64decode(COVER)
    comment = b"\xff\xfe" + (38402).to_bytes(2, "big") + b"x" * 38400
    large = base64.b64encode(image[:2] + comment * 2 + image[2:]).decode()
    assert 96 * 1024 < len(large) < 128 * 1024
    data = SNAPSHOT | {"sensors": [album_row(value=large)], "healthy": False}
    assert validate_message(data, "snapshot")["sensors"] == [album_row(value=large)]


@pytest.mark.parametrize("changes", [{"source": "invented"}, {"kind": "gauge"}, {"state_class": "future_class"}])
def test_readings_from_newer_apps_are_skipped(changes):
    data = copy.deepcopy(SNAPSHOT)
    data["sensors"].append(dict(data["sensors"][0], id="new_reading", **changes))
    assert [row["id"] for row in validate_message(data, "snapshot")["sensors"]] == ["1_0_1"]


def test_nvidia_without_hwinfo():
    data = copy.deepcopy(SNAPSHOT)
    data.update(healthy=False, hwinfo_enabled=False)
    data['sensors'][0].update(id='nvidia_fixture_temperature', source='nvidia', group='NVIDIA GPU')
    result = validate_message(data, 'snapshot')
    assert result['sensors'][0]['available'] is True
    data['sensors'][0].update(value=None, available=False)
    assert validate_message(data, 'snapshot')['sensors'][0]['value'] is None


def lighting_snapshot():
    data = copy.deepcopy(SNAPSHOT)
    data["dynamic_lighting"] = {"enabled": True, "control_enabled": True, "cloud": False, "devices": [
        {
            "id": "win_lighting_" + "a" * 24,
            "name": "Keyboard",
            "available": True,
            "lamp_count": 104,
            "rgb": [1, 2, 255],
            "brightness": 75,
        }
    ]}
    return data


def test_dynamic_lighting_state():
    data = lighting_snapshot()
    assert validate_message(data, "snapshot", "pc-1")["dynamic_lighting"]["devices"][0]["brightness"] == 75
    data["dynamic_lighting"]["devices"][0].update(rgb=None, brightness=None)
    validate_message(data, "snapshot", "pc-1")


@pytest.mark.parametrize(
    "key,value",
    [("id", "raw-device-path"), ("available", 1), ("rgb", [1, 2, 256]), ("rgb", [True, 2, 3]), ("brightness", float("nan")), ("brightness", 101), ("lamp_count", -1)],
)
def test_dynamic_lighting_rejects_invalid_devices(key, value):
    data = lighting_snapshot()
    data["dynamic_lighting"]["devices"][0][key] = value
    with pytest.raises(ProtocolError):
        validate_message(data, "snapshot", "pc-1")


def test_dynamic_lighting_duplicate_and_permission_validation():
    data = lighting_snapshot()
    data["dynamic_lighting"]["devices"] *= 2
    with pytest.raises(ProtocolError):
        validate_message(data, "snapshot", "pc-1")
    data = lighting_snapshot()
    data["dynamic_lighting"]["control_enabled"] = "true"
    with pytest.raises(ProtocolError):
        validate_message(data, "snapshot", "pc-1")


@pytest.mark.parametrize("module,keys", [
    ("wallpaper", ("control_enabled", "share_path", "cloud")),
    ("beacn", ("control_enabled", "cloud")),
])
def test_restarted_qt_permission_flags(module, keys):
    for text, expected in (("true", True), ("false", False)):
        frame = copy.deepcopy(SNAPSHOT)
        frame[module] = {key: text for key in keys}
        result = validate_message(frame, "snapshot")
        assert all(result[module][key] is expected for key in keys)
    for bad in ("yes", "0", "False", 1, None, [], {}):
        frame = copy.deepcopy(SNAPSHOT)
        frame[module] = {keys[0]: bad}
        with pytest.raises(ProtocolError):
            validate_message(frame, "snapshot")



@pytest.mark.parametrize("choices", [None, [], {}, {"remote_enabled": True},
    {"remote_enabled": "true", "mqtt_enabled": False},
    {"remote_enabled": True, "mqtt_enabled": 1}])
def test_connection_options_require_both_boolean_flags(choices):
    with pytest.raises(ProtocolError, match="connection options"):
        validate_message(dict(SNAPSHOT, connection_options=choices), "snapshot")


def test_connection_options_are_preserved_for_the_paired_coordinator():
    choices = {"remote_enabled": True, "mqtt_enabled": False}
    assert validate_message(dict(SNAPSHOT, connection_options=choices), "snapshot")["connection_options"] == choices
    newer = choices | {"extra": False}
    assert validate_message(dict(SNAPSHOT, connection_options=newer), "snapshot")["connection_options"] == choices


APP = {
    "version": 1, "control_enabled": False, "logging": False, "restart_available": True,
    "publishing_interval_ms": 1000, "high_interval_ms": 100,
    "uptime_seconds": 120, "cpu_percent": 3.5, "memory_bytes": 123456789,
    "update": {"installed": "0.0.1-beta.16", "latest": None, "release_url": None,
               "checked_at": None, "channel": "beta", "busy": False},
}


def test_app_status_valid_and_unknown_measurements():
    frame = copy.deepcopy(SNAPSHOT) | {"app": copy.deepcopy(APP)}
    assert validate_message(frame, "snapshot")["app"]["cpu_percent"] == 3.5
    frame["app"].update(cpu_percent=None, memory_bytes=None)
    assert validate_message(frame, "snapshot")["app"]["memory_bytes"] is None
    frame["app"]["update"].update(
        latest="0.0.1-beta.17", checked_at="2026-09-27T12:00:00Z",
        release_url="https://github.com/Chuffnugget/what-windows/releases/tag/v0.0.1-beta.17",
    )
    assert validate_message(frame, "snapshot")["app"]["update"]["release_url"] == (
        "https://github.com/Chuffnugget/what-windows/releases/tag/v0.0.1-beta.17"
    )


@pytest.mark.parametrize("release_url", [
    "https://github.com/other/what-windows/releases/tag/v0.0.1-beta.17",
    "https://github.com/Chuffnugget/what-windows-other/releases/tag/v0.0.1-beta.17",
    "https://github.com/Chuffnugget/what-windows/releases/tag/v0.0.1-beta.18",
    "https://github.com/Chuffnugget/what-windows/releases/tag/v0.0.1-beta.17?extra=1",
    [], None,
])
def test_app_update_drops_unrelated_release_urls(release_url):
    frame = copy.deepcopy(SNAPSHOT) | {"app": copy.deepcopy(APP)}
    frame["app"]["update"].update(latest="0.0.1-beta.17", release_url=release_url)
    assert validate_message(frame, "snapshot")["app"]["update"]["release_url"] is None


@pytest.mark.parametrize("key,value", [
    ("version", True), ("control_enabled", "true"), ("logging", 1), ("restart_available", 0),
    ("publishing_interval_ms", 99), ("publishing_interval_ms", 60001),
    ("publishing_interval_ms", 100.5), ("high_interval_ms", 1001),
    ("cpu_percent", float("nan")), ("cpu_percent", 101), ("cpu_percent", True),
    ("memory_bytes", -1), ("uptime_seconds", None),
])
def test_app_status_rejects_invalid_state(key, value):
    app = copy.deepcopy(APP) | {key: value}
    with pytest.raises(ProtocolError):
        validate_message(copy.deepcopy(SNAPSHOT) | {"app": app}, "snapshot")


@pytest.mark.parametrize("key,value", [
    ("installed", "latest"), ("latest", ""),
    ("checked_at", "2026-09-27T12:00:00"), ("checked_at", True),
    ("checked_at", "invalid"), ("channel", "Nightly!"), ("channel", None), ("busy", "false"),
])
def test_app_update_rejects_invalid_state(key, value):
    app = copy.deepcopy(APP)
    app["update"][key] = value
    with pytest.raises(ProtocolError):
        validate_message(copy.deepcopy(SNAPSHOT) | {"app": app}, "snapshot")


def test_app_update_accepts_new_channels():
    app = copy.deepcopy(APP)
    app["update"]["channel"] = "nightly"
    assert validate_message(copy.deepcopy(SNAPSHOT) | {"app": app}, "snapshot")["app"]["update"]["channel"] == "nightly"


CONNECTION = {"id": "a" * 32, "name": "Main House", "type": "api", "status": "connected",
              "scope": "local", "connected_since": 1700000000000, "last_reply": 1700000005000}


def test_named_connections_preserve_identity_and_reject_duplicates():
    rows = [CONNECTION, CONNECTION | {"id": "b" * 32, "name": "Other House", "type": "mqtt"}]
    frame = copy.deepcopy(SNAPSHOT) | {"connections": rows}
    assert validate_message(frame, "snapshot")["connections"] == rows
    frame["connections"].append(CONNECTION)
    with pytest.raises(ProtocolError):
        validate_message(frame, "snapshot")


@pytest.mark.parametrize("field,value", [
    ("id", "bad"), ("name", ""), ("name", "a" * 81), ("name", "private\ntext"),
    ("last_reply", True), ("last_reply", -1), ("last_reply", 253402300799001),
    ("connected_since", float("nan")),
])
def test_invalid_named_connection_metadata(field, value):
    frame = copy.deepcopy(SNAPSHOT) | {"connections": [CONNECTION | {field: value}]}
    with pytest.raises(ProtocolError):
        validate_message(frame, "snapshot")


@pytest.mark.parametrize("field,value", [("type", "http"), ("status", "anything"), ("scope", [])])
def test_named_connections_from_newer_apps_are_skipped(field, value):
    frame = copy.deepcopy(SNAPSHOT) | {"connections": [CONNECTION, CONNECTION | {"id": "b" * 32, field: value}]}
    assert validate_message(frame, "snapshot")["connections"] == [CONNECTION]


def test_named_connections_drop_unknown_fields():
    frame = copy.deepcopy(SNAPSHOT) | {"connections": [CONNECTION | {"token": "must not be published"}]}
    assert validate_message(frame, "snapshot")["connections"] == [CONNECTION]


CONNECTION_CONFIG = {"revision": "a" * 32, "preferred": "api", "remote_enabled": True,
                     "mqtt_enabled": False, "direct_host": "192.0.2.1", "direct_port": 48765,
                     "fingerprint": "b" * 64}


def test_connection_configuration_is_optional_and_preserved():
    frame = copy.deepcopy(SNAPSHOT) | {"connection_config": CONNECTION_CONFIG}
    assert validate_message(frame, "snapshot")["connection_config"] == CONNECTION_CONFIG
    validate_message(copy.deepcopy(SNAPSHOT), "snapshot")


@pytest.mark.parametrize("field,value", [
    ("revision", "stale"), ("preferred", "both"), ("mqtt_enabled", 1), ("remote_enabled", "true"),
    ("direct_host", "https://192.0.2.1"), ("direct_host", "bad\x00host"), ("direct_port", 0),
    ("direct_port", 65536), ("direct_port", True), ("fingerprint", "00"),
])
def test_connection_configuration_rejects_invalid_fields(field, value):
    frame = copy.deepcopy(SNAPSHOT) | {"connection_config": CONNECTION_CONFIG | {field: value}}
    with pytest.raises(ProtocolError):
        validate_message(frame, "snapshot")


def test_connection_configuration_drops_unknown_fields():
    frame = copy.deepcopy(SNAPSHOT) | {"connection_config": CONNECTION_CONFIG | {"token": "unexpected"}}
    assert validate_message(frame, "snapshot")["connection_config"] == CONNECTION_CONFIG


def test_control_state_from_newer_apps():
    frame = copy.deepcopy(SNAPSHOT) | {"controls": {
        "version": 1,
        "permissions": {"media": True, "power": False, "power_plan": True, "urls": False, "monitor": False, "future": True},
        "values": {"win_audio_volume": 40, "future_value": 1},
        "power": {"plans": [], "modes": {"ac": "Balanced", "dc": "Quiet", "usb": "Balanced"}},
    }}
    controls = validate_message(frame, "snapshot")["controls"]
    assert set(controls["permissions"]) == {"media", "power", "power_plan", "urls", "monitor"}
    assert controls["values"] == {"win_audio_volume": 40}
    assert controls["power"]["modes"] == {"ac": "Balanced"}


def test_album_art_is_never_a_control_value():
    # A buggy PC that mirrors the Base64 reading into controls.values must not
    # invalidate the whole frame; the oversized value is dropped instead.
    frame = copy.deepcopy(SNAPSHOT) | {"controls": {
        "version": 1,
        "permissions": {"media": True},
        "values": {"win_media_state": "Playing", "win_media_album_art": "/9j/4A==" * 30000},
        "power": {"plans": []},
    }}
    controls = validate_message(frame, "snapshot")["controls"]
    assert controls["values"] == {"win_media_state": "Playing"}


@pytest.mark.parametrize("keys, expected", [
    ({"ac": "balanced", "dc": "efficiency"}, {"ac": "balanced", "dc": "efficiency"}),
    ({"ac": "future", "dc": "performance", "usb": "balanced"}, {"dc": "performance"}),
])
def test_stable_power_modes(keys, expected):
    frame = copy.deepcopy(SNAPSHOT)
    frame["controls"] = {
        "version": 1, "permissions": {}, "values": {},
        "power": {"plans": [], "mode_keys": keys},
    }
    assert validate_message(frame, "snapshot")["controls"]["power"]["mode_keys"] == expected


def test_malformed_power_mode_keys():
    frame = copy.deepcopy(SNAPSHOT)
    frame["controls"] = {
        "version": 1, "permissions": {}, "values": {},
        "power": {"plans": [], "mode_keys": []},
    }
    with pytest.raises(ProtocolError, match="Invalid power mode keys"):
        validate_message(frame, "snapshot")
