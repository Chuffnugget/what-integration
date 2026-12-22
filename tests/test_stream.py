"""Delta reconstruction and legacy compatibility without an HA installation."""
import copy
import pytest
from test_protocol import SNAPSHOT
from what_under_test.protocol import StreamState, ProtocolError


def full():
    return {**copy.deepcopy(SNAPSHOT), "sequence": 1}


def delta(**changes):
    return {**copy.deepcopy(SNAPSHOT), "type": "delta", "sequence": 2,
            "base_sequence": 1, "sensors": [], "removed": [], **changes}


def test_change_remove_heartbeat_and_reconnect():
    stream = StreamState()
    stream.accept(full(), "pc-1", True)
    reading = copy.deepcopy(SNAPSHOT["sensors"][0])
    reading["value"] = 60
    changed = stream.accept(delta(sensors=[reading]), "pc-1", True)
    assert changed["sensors"][0]["value"] == 60
    heartbeat = stream.accept(delta(sequence=3, base_sequence=2), "pc-1", True)
    assert heartbeat["sensors"] == changed["sensors"]
    assert stream.accept(delta(sequence=4, base_sequence=3, removed=[reading["id"]]), "pc-1", True)["sensors"] == []
    assert StreamState().accept(full(), "pc-1", True)["sensors"] == SNAPSHOT["sensors"]


@pytest.mark.parametrize(
    "frame",
    [delta(), delta(sequence=3), delta(sequence=True), full() | {"sequence": 0}],
)
def test_no_delta_without_full_baseline(frame):
    with pytest.raises(ProtocolError):
        StreamState().accept(frame, "pc-1", True)


@pytest.mark.parametrize("changes", [{"sequence": 3}, {"base_sequence": True},
    {"removed": ["1_0_1", "1_0_1"]}, {"removed": ["1_0_1"], "sensors": SNAPSHOT["sensors"]},
    {"device_id": "wrong"}, {"sensors": SNAPSHOT["sensors"] * 2}])
def test_malformed_delta_leaves_baseline_unchanged(changes):
    stream = StreamState()
    stream.accept(full(), "pc-1", True)
    with pytest.raises(ProtocolError):
        stream.accept(delta(**changes), "pc-1", True)
    assert stream.sequence == 1
    assert list(stream.rows.values()) == SNAPSHOT["sensors"]


def test_legacy_snapshot_does_not_require_sequence():
    assert StreamState().accept(copy.deepcopy(SNAPSHOT), "pc-1")["sensors"] == SNAPSHOT["sensors"]


def test_delta_cannot_be_used_without_negotiation():
    with pytest.raises(ProtocolError):
        StreamState().accept(delta(), "pc-1")


@pytest.mark.parametrize("negotiated", [False, True])
def test_optional_metadata_omission_replacement_and_snapshot_revocation(negotiated):
    stream = StreamState(metadata_deltas=negotiated)
    mixer = {"enabled": True, "connected": True, "control_enabled": True, "cloud": False}
    first = stream.accept(full() | {"selected_sensor_ids": ["one"], "voicemeeter": mixer}, "pc-1", True)
    unchanged = stream.accept(delta(), "pc-1", True)
    for key in ("selected_sensor_ids", "voicemeeter"):
        assert (key in unchanged) == negotiated
        if negotiated:
            assert unchanged[key] is first[key]
    with pytest.raises(ProtocolError):
        stream.accept(delta(sequence=3, base_sequence=2, selected_sensor_ids="bad"), "pc-1", True)
    replaced = stream.accept(delta(sequence=3, base_sequence=2, selected_sensor_ids=[],
                                   voicemeeter=mixer | {"control_enabled": False}), "pc-1", True)
    assert replaced["selected_sensor_ids"] == [] and not replaced["voicemeeter"]["control_enabled"]
    reset = stream.accept(full() | {"sequence": 4}, "pc-1", True)
    assert "selected_sensor_ids" not in reset and "voicemeeter" not in reset
    assert "selected_sensor_ids" not in stream.accept(delta(sequence=5, base_sequence=4), "pc-1", True)


@pytest.mark.parametrize("negotiated", [False, True])
def test_flux_grants_require_negotiation_and_clear_on_snapshot(negotiated):
    stream = StreamState(metadata_deltas=True, flux_deltas=negotiated)
    controls = {"extended_enabled": True, "control_enabled": True, "available": True, "actions": ["warmer"]}
    first = stream.accept(full() | {"flux": controls}, "pc-1", True)
    unchanged = stream.accept(delta(), "pc-1", True)
    assert ("flux" in unchanged) == negotiated
    if negotiated:
        assert unchanged["flux"] is first["flux"]
    revoked = controls | {"control_enabled": False, "actions": []}
    assert stream.accept(delta(sequence=3, base_sequence=2, flux=revoked), "pc-1", True)["flux"] == revoked
    assert "flux" not in stream.accept(full() | {"sequence": 4}, "pc-1", True)
    assert "flux" not in stream.accept(delta(sequence=5, base_sequence=4), "pc-1", True)


def test_internal_delta_hints_preserve_baseline_and_ignore_wire_claims():
    stream = StreamState()
    first = stream.accept(full(), "pc-1", True)
    reading = copy.deepcopy(SNAPSHOT["sensors"][0])
    reading["value"] = 77
    second = stream.accept(delta(sensors=[reading], changed_ids=["forged"]), "pc-1", True)
    assert second.baseline is first.readings
    assert second.changed_ids == {reading["id"]}
    assert first.readings[reading["id"]]["value"] != 77
    heartbeat = stream.accept(delta(sequence=3, base_sequence=2), "pc-1", True)
    assert heartbeat.baseline is second.readings
    assert heartbeat.changed_ids == set()
    removed = stream.accept(delta(sequence=4, base_sequence=3, removed=[reading["id"]]), "pc-1", True)
    assert removed.changed_ids == {reading["id"]}
    assert not removed.readings


@pytest.mark.parametrize("source,identifier,unit", [
    ("obs", "obs_fps", "fps"), ("network", "network_ping_ms", "ms"),
])
def test_monitor_availability_across_full_and_delta_streams(source, identifier, unit):
    initial = full()
    row = initial["sensors"][0]
    row.update(id=identifier, source=source, unit=unit, value=59.94)
    stream = StreamState()
    assert stream.accept(initial, "pc-1", True)["sensors"][0]["source"] == source
    row = row | {"available": False, "value": None}
    update = stream.accept(delta(sensors=[row]), "pc-1", True)["sensors"][0]
    assert update["value"] is None and update["available"] is False


def test_coretemp_source_survives_full_and_delta_streams():
    initial = full()
    row = initial["sensors"][0]
    row.update(id="coretemp_cpu_0_core_0_temperature", source="coretemp", value=54.5)
    stream = StreamState()
    assert stream.accept(initial, "pc-1", True)["sensors"][0]["source"] == "coretemp"
    changed = copy.deepcopy(row)
    changed["value"] = 55
    assert stream.accept(delta(sensors=[changed]), "pc-1", True)["sensors"][0]["value"] == 55


@pytest.mark.parametrize("include_optional", [False, True], ids=["two-fields", "four-fields"])
def test_flux_readings_keep_independent_availability_across_deltas(include_optional):
    stream = StreamState()
    common = {"group": "f.lux", "source": "flux", "kind": "number", "type": 0,
              "state_class": "measurement", "available": True}
    colour = common | {"id": "flux_colour_temperature", "name": "Colour temperature", "unit": "K", "value": 4800}
    brightness = common | {"id": "flux_relative_brightness", "name": "Relative brightness", "unit": "%", "value": 50}
    rows = [colour, brightness]
    if include_optional:
        rows.extend([
            common | {"id": "flux_unit_fade", "name": "Unit fade", "unit": "", "value": 0.375},
            common | {"id": "flux_hue_colour_temperature", "name": "Hue colour temperature", "unit": "K", "value": 3050},
        ])
    initial = stream.accept(full() | {"sensors": rows}, "pc-1", True)
    assert initial.readings == {row["id"]: row for row in rows}
    dark = stream.accept(delta(sensors=[brightness | {"value": 0}]), "pc-1", True)
    assert dark.readings[brightness["id"]]["value"] == 0
    assert dark.readings[colour["id"]] == colour
    unavailable = [row | {"available": False, "value": None} for row in rows]
    stale = stream.accept(delta(sequence=3, base_sequence=2, sensors=unavailable), "pc-1", True)
    assert stale["sensors"] == unavailable
    restored = stream.accept(delta(sequence=4, base_sequence=3, sensors=rows), "pc-1", True)
    assert restored.readings == initial.readings


def test_unchanged_delta_reuses_baseline_without_mutating_old_frames():
    import copy
    from test_protocol import SNAPSHOT
    from what_under_test.protocol import StreamState, ProtocolError
    stream = StreamState()
    original = copy.deepcopy(SNAPSHOT) | {"sequence": 1}
    first = stream.accept(original, "pc-1", True)
    heartbeat = original | {"type": "delta", "sequence": 2, "base_sequence": 1, "sensors": [], "removed": []}
    second = stream.accept(heartbeat, "pc-1", True)
    assert second.readings is first.readings
    assert second["sensors"] is first["sensors"]
    assert second.changed_ids == set()
    changed = copy.deepcopy(original["sensors"][0]) | {"value": 99}
    third = stream.accept(
        heartbeat | {"sequence": 3, "base_sequence": 2, "sensors": [changed]},
        "pc-1",
        True,
    )
    assert first["sensors"][0]["value"] == 55.5
    assert third["sensors"][0]["value"] == 99
    assert third.readings is not first.readings
    assert third.baseline is second.readings
    assert third.changed_ids == {changed["id"]}
    with pytest.raises(ProtocolError):
        stream.accept(
            heartbeat | {"sequence": 4, "base_sequence": 3, "publish_seconds": 0},
            "pc-1",
            True,
        )
    assert stream.sequence == 3
    assert stream.rows is third.readings


def test_removing_an_unknown_reading_is_ignored():
    stream = StreamState()
    stream.accept(full(), "pc-1", True)
    assert len(stream.accept(delta(removed=["skipped_by_older_integration"]), "pc-1", True)["sensors"]) == 1


@pytest.mark.parametrize("transport", ["api", "mqtt"])
@pytest.mark.parametrize("field", ["source", "kind", "state_class"])
def test_future_metadata_replaces_existing_reading_on_both_transports(transport, field):
    from what_under_test.api import encode_payload
    from what_under_test.mqtt_transport import decode, encode
    from what_under_test.protocol import decode_json

    stream = StreamState(metadata_deltas=True)

    def receive(frame):
        if transport == "mqtt":
            _, decoded = decode("test", "pc", encode("test", "pc", "e", "s", frame["sequence"], frame))
        else:
            decoded = decode_json(encode_payload(frame))
        return stream.accept(decoded, "pc-1", True)

    row = SNAPSHOT["sensors"][0]
    other = row | {"id": "other"}
    first = receive(full() | {"sensors": [row, other], "selected_sensor_ids": [row["id"], "other"]})
    future = row | {field: "new_format", "available": False, "value": None}
    changed = receive(delta(sensors=[future, other | {"value": 18}, future | {"id": "new"}]))
    assert changed.changed_ids == {row["id"], "other"}
    assert changed["sensors"] == [other | {"value": 18}]
    assert changed["selected_sensor_ids"] == first["selected_sensor_ids"]
    assert first.readings[row["id"]] == row
    heartbeat = receive(delta(sequence=3, base_sequence=2))
    assert heartbeat.readings is changed.readings and not heartbeat.changed_ids
    restored = receive(delta(sequence=4, base_sequence=3, sensors=[row]))
    assert restored.readings[row["id"]] == row and restored.changed_ids == {row["id"]}
    snapshot = receive(full() | {"sequence": 5, "sensors": [row | {field: "new_format"}, other]})
    assert snapshot["sensors"] == [other]


@pytest.mark.parametrize("change", [
    {"id": ""}, {"id": []}, {"source": []}, {"kind": None}, {"state_class": 1},
    {"source": ""}, {"kind": ""},
])
def test_malformed_metadata_does_not_remove_live_readings(change):
    stream = StreamState()
    baseline = stream.accept(full(), "pc-1", True)
    with pytest.raises(ProtocolError):
        stream.accept(delta(sensors=[SNAPSHOT["sensors"][0] | {"source": "future"} | change]), "pc-1", True)
    assert stream.sequence == 1 and stream.rows is baseline.readings


def test_unsupported_reading_cannot_conflict_with_change_or_removal():
    stream = StreamState()
    baseline = stream.accept(full(), "pc-1", True)
    row = SNAPSHOT["sensors"][0]
    future = row | {"kind": "future"}
    for frame in (delta(sensors=[future, row]), delta(sensors=[future], removed=[row["id"]]),
                  full() | {"sequence": 2, "sensors": [row, future]}):
        with pytest.raises(ProtocolError):
            stream.accept(frame, "pc-1", True)
        assert stream.sequence == 1 and stream.rows is baseline.readings
