"""Discovery must yield between registry calls and respect later snapshots."""
import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest

pytest.importorskip("homeassistant")


def _platform(hass, entry):
    from conftest import HELLO
    from custom_components.what.coordinator import WhatCoordinator
    from custom_components.what.reading_platform import setup_readings

    with patch("custom_components.what.coordinator.async_get_clientsession", return_value=None):
        coordinator = WhatCoordinator(hass, entry)
    coordinator.hello = HELLO
    cleanup = []
    platform = SimpleNamespace(runtime_data=coordinator, async_on_unload=cleanup.append)
    batches = []

    def add(binary):
        def factory(_coordinator, key, row):
            assert (row["kind"] == "binary") == binary
            return key, row["value"]

        setup_readings(platform, batches.append, factory, binary=binary, exclude={"app_cpu"})

    return coordinator, add, batches, cleanup


def _rows():
    return [dict(id=str(i), kind="binary" if i % 2 else "number",
                 available=True, value=True if i % 2 else i) for i in range(256)]


@pytest.mark.asyncio
async def test_capacity_tracks_this_pc_across_platforms_and_reloads_after_cleanup(flow_hass, paired_entry):
    from unittest.mock import AsyncMock
    from homeassistant.helpers import entity_platform, entity_registry as er

    coordinator, _, _, _ = _platform(flow_hass, paired_entry)
    registry = er.async_get(flow_hass)
    pc = paired_entry.unique_id
    registry.async_get_or_create("sensor", "what", "other_pc")
    registry.async_get_or_create("sensor", "what", f"{pc}_disabled", config_entry=paired_entry,
                                 disabled_by=er.RegistryEntryDisabler.USER)
    capacity = coordinator.client.entity_capacity
    assert capacity() == (0, entity_platform.MAX_ENABLED_ENTITIES_PER_CONFIG_ENTRY)
    with patch.object(entity_platform, "MAX_ENABLED_ENTITIES_PER_CONFIG_ENTRY", 2):
        registry.async_get_or_create("button", "what", f"{pc}_power", config_entry=paired_entry)
        old = registry.async_get_or_create("sensor", "what", f"{pc}_old", config_entry=paired_entry)
        assert capacity() == (2, 2)
        coordinator._accept({"sensors": [], "selected_sensor_ids": ["disabled"]})
        maintenance = coordinator.entity_maintenance
        with patch.object(flow_hass.config_entries, "async_reload", AsyncMock()) as reload_entry:
            preview = await maintenance.async_device_action("preview")
            assert maintenance.state["entities"] == [old.entity_id]
            assert capacity() == (2, 2)
            await maintenance.async_device_action("remove", token=preview["token"])
            reload_entry.assert_awaited_once_with(paired_entry.entry_id)
            assert capacity() == (1, 2)
    with patch.object(entity_platform, "MAX_ENABLED_ENTITIES_PER_CONFIG_ENTRY", None):
        assert capacity() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("online", [True, False])
async def test_discovery_uses_latest_rows_once_and_yields(flow_hass, paired_entry, online):
    c, add, batches, cleanup = _platform(flow_hass, paired_entry)
    rows = _rows() + [dict(id="app_cpu", kind="number", available=True, value=12)]
    if online:
        c._accept({"sensors": rows})
    add(False)
    add(True)
    if not online:
        c._accept({"sensors": rows})
    # A heartbeat, removal, replacement and reappearance all arrive before
    # the catalogue drains. The old sensor values must never be registered.
    c._accept({"sensors": rows})
    c._accept({"sensors": rows[2:]})
    latest = [row | {"value": False if row["kind"] == "binary" else 999} for row in rows[1:-1]]
    c._accept({"sensors": latest})
    await asyncio.sleep(0)
    assert sum(map(len, batches)) < len(latest)
    await flow_hass.async_block_till_done()
    actual = [item for batch in batches for item in batch]
    assert len(actual) == len(latest)
    assert dict(actual) == {row["id"]: row["value"] for row in latest}
    assert max(map(len, batches)) <= 16
    c._accept({"sensors": rows})
    assert batches[-1] == [("0", 0)]
    for remove in cleanup:
        remove()


@pytest.mark.asyncio
async def test_unload_stops_queued_registration(flow_hass, paired_entry):
    c, add, batches, cleanup = _platform(flow_hass, paired_entry)
    add(True)
    add(False)
    c._accept({"sensors": _rows()})
    async with asyncio.timeout(3):
        while not batches:
            await asyncio.sleep(0.001)
    for remove in cleanup:
        remove()
    count = sum(map(len, batches))
    assert 0 < count < 256
    c._accept({"sensors": []})
    c._accept({"sensors": _rows()})
    await flow_hass.async_block_till_done()
    assert sum(map(len, batches)) == count


@pytest.mark.asyncio
async def test_stream_finishes_bulk_updates_before_next_frame(flow_hass, paired_entry):
    from custom_components.what.const import ReadingContext
    from custom_components.what.coordinator import UpdateFailed

    c, _, _, _ = _platform(flow_hass, paired_entry)
    rows = _rows()
    events = {row["id"]: [] for row in rows}
    for key in events:
        c.async_add_listener(
            lambda key=key: events[key].append(c.readings[key]["value"] if c.last_update_success else None),
            ReadingContext(key),
        )
    snapshot = {"sensors": rows}
    changed = {"sensors": [row | {"value": False if row["kind"] == "binary" else 999} for row in rows]}
    frames = asyncio.Queue()
    for frame in (snapshot, changed, changed):
        frames.put_nowait(frame)
    c.client.receive_snapshot = frames.get
    reader = asyncio.create_task(c._read_active())
    try:
        await asyncio.sleep(0)
        assert 0 < sum(map(len, events.values())) < len(rows)
        async with asyncio.timeout(3):
            while not frames.empty():
                await asyncio.sleep(0)
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
    await c._stream_update(c.async_set_update_error, UpdateFailed("Disconnected"))
    await c._stream_update(c._accept, changed, activated=True)
    for first, second in zip(rows, changed["sensors"], strict=True):
        assert events[first["id"]] == [first["value"], second["value"], None, second["value"]]


@pytest.mark.asyncio
async def test_handover_during_bulk_delivery_keeps_unchanged_values(flow_hass, paired_entry):
    from custom_components.what.const import ReadingContext

    c, _, _, _ = _platform(flow_hass, paired_entry)
    rows = _rows()
    seen = []
    for row in rows:
        key = row["id"]
        c.async_add_listener(lambda key=key: seen.append(key), ReadingContext(key))
    update = asyncio.create_task(c._stream_update(c._accept, {"sensors": rows}))
    await asyncio.sleep(0)
    assert 0 < len(seen) < len(rows)
    update.cancel()
    with pytest.raises(asyncio.CancelledError):
        await update
    await c._stream_update(c._accept, {"sensors": rows}, activated=True)
    assert len(seen) == len(set(seen)) == len(rows)
