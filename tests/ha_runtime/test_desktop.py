"""Exercise the WHAT Desktop grant boundary and wire replies against HA core."""
import asyncio
import base64
import json
import uuid
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.light import ColorMode, LightEntityFeature
from homeassistant.config_entries import ConfigEntries
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er

from custom_components.what.desktop_bridge import DesktopBridge
from custom_components.what import desktop_templates
from custom_components.what.desktop_catalog import ADVANCED, CONTROL, CONTROL_ALL_LIGHTS, DESKTOP_ACCESS, PRESETS, VIEW, VIEW_ALL, stable_keys

pytestmark = pytest.mark.asyncio


class Socket:
    def __init__(self):
        self.frames = []

    async def send_json(self, data):
        self.frames.append(data)


async def request(bridge, op, **params):
    identifier = uuid.uuid4().hex
    await bridge._process(identifier, {"op": op, **params})
    return next(frame for frame in reversed(bridge.ws.frames) if frame.get("id") == identifier)


async def test_registry_without_state_is_distinct_from_unavailable(flow_hass, paired_entry):
    sensor = er.async_get(flow_hass).async_get_or_create("sensor", "example", "printer")
    flow_hass.config_entries.async_update_entry(paired_entry, options={VIEW: [sensor.id], VIEW_ALL: False})
    bridge = DesktopBridge(flow_hass, paired_entry, Socket())
    binding = {"entity_id": sensor.entity_id}
    try:
        reply = await request(bridge, "subscribe", bindings=[binding])
        row, = reply["rows"]
        assert row["domain"] == "sensor" and row["state_present"] is False and not row["available"]
        flow_hass.states.async_set(sensor.entity_id, "unavailable")
        present = bridge.catalog.row(binding)
        assert present["state"] == "unavailable" and "state_present" not in present
        flow_hass.states.async_remove(sensor.entity_id)
        assert bridge._check_row(present)["state_present"] is False
        flow_hass.config_entries.async_update_entry(paired_entry, options={VIEW: [], VIEW_ALL: False})
        blocked = bridge._safe_row(binding)
        assert "domain" not in blocked and "state_present" not in blocked
    finally:
        await bridge.close()


async def test_display_layout_only_shares_safe_geometry(flow_hass, paired_entry):
    hass = flow_hass
    registry = er.async_get(hass)
    item = registry.async_get_or_create("sensor", "what", "fixture-pc_windows_displays_arrangement",
                                        config_entry=paired_entry)
    other = registry.async_get_or_create("sensor", "example", "fixture_windows_displays_arrangement")
    first = {"x": -1920, "y": 0, "width": 1920, "height": 1080}
    monitors = [first | {"enabled": True, "primary": True, "id": "private", "name": "private"},
                first | {"enabled": False}, first | {"enabled": True, "width": 10**9}]
    for row in (item, other):
        hass.states.async_set(row.entity_id, 1, {"monitors": monitors})
    hass.config_entries.async_update_entry(paired_entry, options={VIEW: [item.entity_id, other.entity_id]})
    await hass.async_block_till_done()
    bridge = DesktopBridge(hass, paired_entry, Socket())
    try:
        result = await request(bridge, "subscribe", bindings=[{"entity_id": item.entity_id},
                                                              {"entity_id": other.entity_id}])
        assert result["ok"]
        safe, untrusted = result["rows"]
        assert safe["display_layout"] == [first | {"primary": True, "number": 1}]
        assert "private" not in json.dumps(safe) and "monitors" not in safe["attributes"]
        assert "display_layout" not in untrusted
        hass.config_entries.async_update_entry(paired_entry, options={VIEW: [other.entity_id]})
        assert "display_layout" not in bridge._check_row(safe)
    finally:
        await bridge.close()


async def test_script_toggle_requires_an_explicit_controllable_script(flow_hass, paired_entry):
    hass = flow_hass
    calls = []

    @callback
    def record(call):
        calls.append((call.service, call.data))

    hass.states.async_set("script.demo", "off")
    for service in ("demo", "turn_on", "turn_off", "toggle"):
        hass.services.async_register("script", service, record)
    hass.config_entries.async_update_entry(paired_entry, options={CONTROL: ["script.demo"]})
    await hass.async_block_till_done()
    bridge = DesktopBridge(hass, paired_entry, Socket())
    binding = {"entity_id": "script.demo"}
    try:
        schemas = {"script": {"demo": {"fields": {}}}}
        with patch("custom_components.what.desktop_bridge.async_get_all_descriptions", return_value=schemas):
            allowed = await request(bridge, "action", action="script.toggle", binding=binding)
            assert allowed["ok"]
            assert calls == [("toggle", binding)]
            for bad in ({"entity_id": "script.other"}, {"variables": {"unexpected": 1}}):
                assert not (await request(bridge, "action", action="script.toggle", binding=binding, data=bad))["ok"]
            schemas["script"]["demo"]["fields"] = {"room": {"required": True, "selector": {"text": {}}}}
            hass.services.async_remove("script", "demo")
            hass.services.async_register("script", "demo", record)
            await hass.async_block_till_done()
            assert not (await request(bridge, "action", action="script.toggle", binding=binding))["ok"]
            hass.config_entries.async_update_entry(paired_entry, options={VIEW: ["script.demo"]})
            await hass.async_block_till_done()
            assert not (await request(bridge, "action", action="script.demo", binding=binding,
                                      data={"room": "Hall"}))["ok"]
            assert len(calls) == 1
    finally:
        await bridge.close()


async def test_continuous_search_retries_at_same_offset_after_busy(flow_hass, paired_entry):
    hass = flow_hass
    names = [f"sensor.terminal_{index:04d}" for index in range(51)]
    for entity_id in names:
        hass.states.async_set(entity_id, "1")
    hass.config_entries.async_update_entry(paired_entry, options={VIEW: names, VIEW_ALL: False})
    bridge = DesktopBridge(hass, paired_entry, Socket())

    async def submit(offset):
        identifier = uuid.uuid4().hex
        await bridge.submit({"id": identifier, "op": "search", "kind": "all", "offset": offset,
                             "continuous": True, "limit": 25})
        await hass.async_block_till_done()
        return next(frame for frame in bridge.ws.frames if frame["id"] == identifier)

    try:
        first = await submit(0)
        assert [r["entity_id"] for r in first["rows"]] == names[:25]
        # Existing requests on this route share the same one-second budget.
        bridge.recent.clear()
        bridge.recent.extend([hass.loop.time()] * 40)
        busy = await submit(25)
        assert busy["code"] == "busy" and busy["ok"] is False and "rows" not in busy
        bridge.recent.clear()
        bridge.recent.extend([hass.loop.time() - 2] * 40)
        second = await submit(25)
        last = await submit(50)
        assert [r["entity_id"] for r in second["rows"] + last["rows"]] == names[25:]
    finally:
        await bridge.close()


async def test_continuous_search_reuses_only_order_and_observes_changes(flow_hass, paired_entry):
    hass = flow_hass
    ids = [f"sensor.scroll_{n:04d}" for n in range(1000)]
    for name in ids:
        hass.states.async_set(name, "1")
    hass.config_entries.async_update_entry(paired_entry, options={VIEW: ids, VIEW_ALL: False})
    bridge = DesktopBridge(hass, paired_entry, Socket())
    catalog = bridge.catalog
    try:
        with patch.object(catalog, "_candidate_ids", wraps=catalog._candidate_ids) as scans:
            async def page(offset, query="scroll"):
                response = await request(bridge, "search", query=query, offset=offset, continuous=True)
                assert response["ok"]
                return response

            initial = await page(0)
            assert initial["total"] == 1000 and len(initial["rows"]) == 25
            hass.states.async_set(ids[25], "79")
            second = await page(25)
            assert second["rows"][0]["entity_id"] == ids[25]
            assert second["rows"][0]["state"] == "79"
            assert second["domains"] == ["sensor"]
            assert (await page(50))["rows"][0]["entity_id"] == ids[50]
            assert scans.call_count == 1
            assert (await page(25, "9999"))["total"] == 0
            assert scans.call_count == 2
            await page(0)
            with patch("custom_components.what.desktop_catalog.monotonic", return_value=10**12):
                await page(25)
                assert scans.call_count == 4
            hass.states.async_remove(ids[50])
            missing = (await page(50))["rows"][0]
            # A selected name remains visible as unavailable until unshared.
            assert missing["entity_id"] == ids[50] and missing["available"] is False
            assert scans.call_count == 4
            replacement = er.async_get(hass).async_get_or_create(
                "sensor", "example", "replacement", suggested_object_id="scroll_0050")
            assert replacement.entity_id == ids[50]
            hass.states.async_set(ids[50], "42")
            await page(50)
            assert scans.call_count == 5
            hass.config_entries.async_update_entry(paired_entry, options={VIEW: ids[:4], VIEW_ALL: False})
            revoked = await page(75)
            assert revoked["total"] == 4 and revoked["rows"] == []
            assert scans.call_count == 6
    finally:
        await bridge.close()


@pytest.mark.parametrize("offset", [0, 25])
@pytest.mark.parametrize("dropped", [1, 25])
async def test_continuous_search_does_not_end_early_on_stale_batch(flow_hass, paired_entry, offset, dropped):
    hass = flow_hass
    registry = er.async_get(hass)
    sensors = [registry.async_get_or_create("sensor", "example", f"moving_{n:03d}",
                                           suggested_object_id=f"moving_{n:03d}") for n in range(60)]
    for sensor in sensors:
        hass.states.async_set(sensor.entity_id, "1")
    hass.config_entries.async_update_entry(paired_entry, options={VIEW: [s.id for s in sensors], VIEW_ALL: False})
    bridge = DesktopBridge(hass, paired_entry, Socket())
    ready = asyncio.Event()
    send = bridge._send
    params = {"kind": "all", "continuous": True, "limit": 25, "offset": offset}

    async def pause(message, **kwargs):
        assert len(message["rows"]) == 25
        ready.set()
        await send(message, **kwargs)

    try:
        if offset:
            assert (await request(bridge, "search", continuous=True, kind="all"))["total"] == 60
        with patch.object(bridge, "_send", side_effect=pause):
            async with bridge.send_lock:
                pending = asyncio.create_task(request(bridge, "search", **params))
                await asyncio.wait_for(ready.wait(), 2)
                for sensor in sensors[offset:offset + dropped]:
                    registry.async_update_entity(sensor.entity_id, disabled_by=er.RegistryEntryDisabler.USER)
            result = await pending
        # The existing picker retries busy at the same offset. An empty success
        # would be interpreted as the end, hiding the remaining shared devices.
        assert not result["ok"] and result["code"] == "busy" and "rows" not in result
        page = await request(bridge, "search", **params)
        assert page["ok"] and page["total"] == 60 - dropped
        assert [r["entity_id"] for r in page["rows"]] == [
            sensor.entity_id for sensor in sensors[offset + dropped:offset + dropped + 25]
        ]
    finally:
        await bridge.close()


@pytest.mark.parametrize("change", ["disable", "rename"])
async def test_continuous_search_rebuilds_stale_batch_during_scan(flow_hass, paired_entry, change):
    hass = flow_hass
    registry = er.async_get(hass)
    sensors = [registry.async_get_or_create("sensor", "example", f"scan_{n:03d}",
                                           suggested_object_id=f"scan_{n:03d}") for n in range(70)]
    ids = [sensor.entity_id for sensor in sensors]
    for entity_id in ids:
        hass.states.async_set(entity_id, "1")
    hass.config_entries.async_update_entry(paired_entry, options={VIEW: [s.id for s in sensors], VIEW_ALL: False})
    bridge = DesktopBridge(hass, paired_entry, Socket())
    params = {"kind": "all", "continuous": True, "limit": 25}
    row = bridge.catalog.row
    changed = False

    def update_registry():
        nonlocal changed
        changed = True
        if change == "disable":
            registry.async_update_entity(ids[0], disabled_by=er.RegistryEntryDisabler.USER)
        else:
            registry.async_update_entity(ids[0], name="ZZZ")

    def lookup(binding, **kwargs):
        result = row(binding, **kwargs)
        if binding["entity_id"] == ids[0] and kwargs.get("metadata_only") and not changed:
            # The catalog yields to HA after the 64th metadata lookup.
            asyncio.get_running_loop().call_soon(update_registry)
        return result

    try:
        with patch.object(bridge.catalog, "_candidate_ids", return_value=ids), \
                patch.object(bridge.catalog, "row", side_effect=lookup):
            result = await request(bridge, "search", **params)
        assert changed
        assert not result["ok"] and result["code"] == "busy" and "rows" not in result
        page = await request(bridge, "search", **params)
        assert page["ok"] and page["total"] == (69 if change == "disable" else 70)
        assert [r["entity_id"] for r in page["rows"]] == ids[1:26]
    finally:
        await bridge.close()


async def test_scroll_rebuilds_metadata_when_cached_area_disappears(flow_hass, paired_entry):
    hass = flow_hass
    await ar.async_load(hass)
    room = ar.async_get(hass).async_create("Workshop")
    registry = er.async_get(hass)
    lamp = registry.async_get_or_create("light", "example", "area_lamp")
    registry.async_update_entity(lamp.entity_id, area_id=room.id)
    hass.states.async_set(lamp.entity_id, "on")
    sensors = [f"sensor.page_{n:03d}" for n in range(30)]
    for sensor in sensors:
        hass.states.async_set(sensor, "12")
    hass.config_entries.async_update_entry(paired_entry, options={VIEW: [lamp.id, *sensors], VIEW_ALL: False})
    bridge = DesktopBridge(hass, paired_entry, Socket())
    params = {"kind": "all", "continuous": True, "domain": "sensor"}
    try:
        initial = await request(bridge, "search", **params)
        assert initial["total"] == 30 and initial["domains"] == ["light", "sensor"]
        assert initial["areas"] == [{"id": room.id, "name": "Workshop"}]
        # No page row changed, only an off-page source for the filter menu.
        registry.async_update_entity(lamp.entity_id, disabled_by=er.RegistryEntryDisabler.USER)
        retry = await request(bridge, "search", offset=25, **params)
        assert retry["code"] == "busy" and "Workshop" not in str(retry)
        current = await request(bridge, "search", offset=25, **params)
        assert current["ok"] and current["domains"] == ["sensor"] and not current["areas"]
        assert [row["entity_id"] for row in current["rows"]] == sensors[25:]
    finally:
        await bridge.close()


async def test_device_search_only_matches_shared_rows_and_rechecks_membership(flow_hass, paired_entry):
    hass = flow_hass
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=paired_entry.entry_id, identifiers={("example", "studio")})
    registry = er.async_get(hass)
    lamp = registry.async_get_or_create("light", "example", "desk", device_id=device.id)
    secret = registry.async_get_or_create("sensor", "example", "private", device_id=device.id)
    different = registry.async_get_or_create("switch", "example", "garden")
    for item in (lamp, secret, different):
        hass.states.async_set(item.entity_id, "on")
    hass.config_entries.async_update_entry(paired_entry, options={VIEW: [lamp.id, different.id], VIEW_ALL: False})
    bridge = DesktopBridge(hass, paired_entry, Socket())
    try:
        result = await request(bridge, "search", device_id=device.id)
        assert result["ok"] and result["device_filter"] == device.id
        assert result["total"] == result["shared_total"] == 1
        assert result["domains"] == ["light"] and result["rows"][0]["entity_id"] == lamp.entity_id
        assert secret.entity_id not in str(result)
        assert "device_filter" not in await request(bridge, "search")
        assert (await request(bridge, "search", device_id="0" * 32))["rows"] == []
        for invalid in ("wrong", 123, None, {}, []):
            assert not (await request(bridge, "search", device_id=invalid))["ok"]
        registry.async_update_entity(lamp.entity_id, device_id=None)
        bridge._check_search(result, {("domain", "light"): (lamp.entity_id, lamp.id)})
        assert result["rows"] == [] and result["domains"] == [] and result["total"] == 0
    finally:
        await bridge.close()


async def test_detail_timeout_is_reported_to_the_widget(flow_hass, paired_entry):
    entity_id = "sensor.desk"
    flow_hass.states.async_set(entity_id, "21")
    flow_hass.config_entries.async_update_entry(paired_entry, options={VIEW: [entity_id]})
    bridge = DesktopBridge(flow_hass, paired_entry, Socket())
    try:
        with patch("custom_components.what.desktop_bridge.detail", side_effect=TimeoutError):
            result = await request(bridge, "detail", binding={"entity_id": entity_id}, kind="history")
        assert result["ok"] is False
        assert result["code"] == "timeout"
    finally:
        await bridge.close()


async def test_widget_template_preview_updates_and_action_grants(flow_hass, paired_entry):
    hass = flow_hass
    hass.states.async_set("sensor.level", "unknown")
    hass.states.async_set("input_text.pin", "hidden", {"mode": "password"})
    hass.states.async_set("input_number.lamp", "4", {"min": 0, "max": 100, "step": 1})
    calls = []

    @callback
    def record(call):
        calls.append(call.data["value"])

    hass.services.async_register("input_number", "set_value", record)
    bridge = DesktopBridge(hass, paired_entry, Socket())
    source = "{{ states('sensor.level') | int }}"
    try:
        sub = await request(bridge, "subscribe", bindings=[{"template": source}])
        assert not sub["rows"][0]["available"]
        hass.states.async_set("sensor.level", "19")
        assert desktop_templates.render(bridge.catalog, source) == "19"
        await asyncio.sleep(.15)
        await hass.async_block_till_done()
        row, = bridge.ws.frames[-1]["rows"]
        assert row["state"] == "19" and row["template_id"] == sub["rows"][0]["template_id"]
        samples = ["{% if is_state('sensor.level', '19') %}Level {{ states('sensor.level') }}{% endif %}",
                   "{{ states('input_text.pin') }}", "{{ states.sensor.level.state }}"]
        rows = (await request(bridge, "subscribe", bindings=[{"template": s} for s in samples]))["rows"]
        assert rows[0]["state"] == "Level 19" and rows[1]["state"] == "unavailable"
        assert not rows[2]["available"] and not calls
        command = dict(binding={"entity_id": "input_number.lamp"}, action="input_number.set_value",
                       templates={"value": source})
        hass.states.async_set("sensor.level", "24")
        assert (await request(bridge, "action", **command))["ok"] and calls == [24]
        hass.states.async_set("sensor.level", "203")
        assert not (await request(bridge, "action", **command))["ok"]
        hass.config_entries.async_update_entry(paired_entry, options={VIEW: ["input_number.lamp"], CONTROL: []})
        rows = (await request(bridge, "subscribe", bindings=[{"template": samples[0]}]))["rows"]
        assert not rows[0]["available"]
        assert not (await request(bridge, "action", **command))["ok"] and calls == [24]
    finally:
        await bridge.close()


async def test_action_expression_budget_is_separate_from_literal_fields():
    fields = [{"name": f"field_{i}", "type": "text"} for i in range(24)]
    expressions = {f["name"]: "{{ 1 }}" for f in fields[:16]}
    literals = {f["name"]: "ok" for f in fields[16:]}
    with patch.object(desktop_templates, "render", return_value="1"):
        assert len(desktop_templates.action_values(None, fields, literals, expressions)) == 24
        expressions["field_16"] = literals.pop("field_16")
        with pytest.raises(desktop_templates.DesktopError, match="at most 16 action templates"):
            desktop_templates.action_values(None, fields, literals, expressions)
        with pytest.raises(desktop_templates.DesktopError, match="Invalid action templates"):
            desktop_templates.action_values(None, fields, literals, [])


async def test_numeric_state_chip_uses_only_granted_entities(flow_hass, paired_entry):
    hass = flow_hass
    entity = "sensor.quality"
    hass.config_entries.async_update_entry(paired_entry, options={VIEW: [entity], VIEW_ALL: False})
    bridge = DesktopBridge(hass, paired_entry, Socket())
    try:
        source = "{% if what_is_number('sensor.quality') %}Known{% else %}Unknown{% endif %}"
        assert desktop_templates.dependencies(source) == (entity,)
        for value in ("NaN", "inf", "unknown", "unavailable", "bad", "1e10000"):
            hass.states.async_set(entity, value)
            assert desktop_templates.render(bridge.catalog, source) == "Unknown"
        hass.states.async_set(entity, "-0.125")
        assert desktop_templates.render(bridge.catalog, source) == "Known"
        hass.config_entries.async_update_entry(paired_entry, options={VIEW: [], VIEW_ALL: False})
        with pytest.raises(desktop_templates.DesktopError):
            desktop_templates.render(bridge.catalog, source)
        for bad in ("what_is_number(states('sensor.quality'))", "what_is_number('secret')",
                    "what_is_number('sensor.x', 'sensor.y')"):
            with pytest.raises(desktop_templates.DesktopError):
                desktop_templates.dependencies("{{ " + bad + " }}")
    finally:
        await bridge.close()


async def test_widget_template_signed_filter_literals(flow_hass, paired_entry):
    catalog = DesktopBridge(flow_hass, paired_entry, Socket()).catalog
    for expression, expected in (("175 | round(-1)", "180.0"), ("175 | round(+1)", "175.0"),
                                 ("'unknown' | int(-1)", "-1"), ("'unknown' | float(-2.5)", "-2.5")):
        assert desktop_templates.render(catalog, "{{ " + expression + " }}") == expected
    for expression in ("175 | round(-13)", "1 | round(1 + 1)", "1 | int(false)", "1 | float(1 - 2)",
                       "1 | int(-'bad')", "1 | round(-1.5)", "'x' | default(-1)"):
        with pytest.raises(desktop_templates.DesktopError):
            desktop_templates.dependencies("{{ " + expression + " }}")


async def test_renamed_entity_resumes_on_reenable_without_watching_its_old_name(flow_hass, paired_entry):
    hass = flow_hass
    registry = er.async_get(hass)
    item = registry.async_get_or_create("sensor", "example", "desk", suggested_object_id="desk")
    old = item.entity_id
    hass.states.async_set(old, "42")
    hass.config_entries.async_update_entry(paired_entry, options={VIEW: [item.id], VIEW_ALL: False})
    await hass.async_block_till_done()
    bridge = DesktopBridge(hass, paired_entry, Socket())

    async def wait_for_row(predicate):
        async with asyncio.timeout(3):
            while not predicate(bridge.ws.frames[-1]["rows"][0]):
                await asyncio.sleep(.01)
        assert bridge.ws.frames[-1]["id"] == initial["id"]

    try:
        initial = await request(bridge, "subscribe", bindings=[{"registry_id": item.id, "entity_id": old}])
        assert initial["rows"][0]["state"] == "42"
        new = "sensor.office"
        registry.async_update_entity(old, new_entity_id=new)
        hass.states.async_set(new, "43")
        await wait_for_row(lambda row: row.get("state") == "43")
        assert set(bridge.watched_bindings) == {new}
        registry.async_update_entity(new, disabled_by=er.RegistryEntryDisabler.USER)
        await wait_for_row(lambda row: not row["available"])
        assert not bridge.watched_bindings
        registry.async_get_or_create("sensor", "example", "other", suggested_object_id="desk")
        hass.states.async_set(old, "97")
        registry.async_update_entity(new, disabled_by=None)
        hass.states.async_set(new, "51")
        await wait_for_row(lambda row: row.get("state") == "51")
        assert set(bridge.watched_bindings) == {new}
        registry.async_remove(new)
        await wait_for_row(lambda row: not row["available"])
        assert not bridge.watched_bindings
        assert all(row.get("state") != "97" for f in bridge.ws.frames for row in f["rows"])
    finally:
        await bridge.close()


async def test_reenabling_shared_entity_resumes_template(flow_hass, paired_entry):
    hass = flow_hass
    registry = er.async_get(hass)
    shared = registry.async_get_or_create("sensor", "example", "desk", disabled_by=er.RegistryEntryDisabler.USER)
    private = registry.async_get_or_create("sensor", "example", "private", disabled_by=er.RegistryEntryDisabler.USER)
    hass.config_entries.async_update_entry(paired_entry, options={VIEW: [shared.id], VIEW_ALL: False})
    await hass.async_block_till_done()
    bridge = DesktopBridge(hass, paired_entry, Socket())
    try:
        bindings = [{"template": "{{ states('" + item.entity_id + "') }}"} for item in (shared, private)]
        result = await request(bridge, "subscribe", bindings=bindings)
        assert not any(row["available"] for row in result["rows"])
        assert not bridge.watched_bindings
        assert bridge.registry_only_ids == {shared.entity_id}
        # A change to the unshared entity alone must not trigger a new snapshot.
        registry.async_update_entity(private.entity_id, disabled_by=None)
        hass.states.async_set(private.entity_id, "51")
        await hass.async_block_till_done()
        assert not bridge.reindex and bridge.timer is None
        registry.async_update_entity(shared.entity_id, disabled_by=None)
        hass.states.async_set(shared.entity_id, "19")
        await hass.async_block_till_done()
        async with asyncio.timeout(3):
            while not any(row.get("state") == "19" for row in bridge.ws.frames[-1].get("rows", [])):
                await asyncio.sleep(.02)
        assert set(bridge.watched_bindings) == {shared.entity_id}
        assert not any(row.get("state") == "51" for frame in bridge.ws.frames for row in frame.get("rows", []))
    finally:
        await bridge.close()


@pytest.mark.parametrize("options", [{}, {VIEW: ["sensor.external_meter"]}, {CONTROL_ALL_LIGHTS: True, VIEW: []}])
async def test_state_only_subscription_before_first_reading(flow_hass, paired_entry, options):
    hass = flow_hass
    hass.config_entries.async_update_entry(paired_entry, options=options)
    allowed = "light.external" if CONTROL_ALL_LIGHTS in options else "sensor.external_meter"
    bridge = DesktopBridge(hass, paired_entry, Socket())
    try:
        bindings = [{"entity_id": allowed}, {"entity_id": allowed, "registry_id": "deleted-id"}]
        if options:
            bindings.append({"entity_id": "sensor.private"})
        result = await request(bridge, "subscribe", bindings=bindings)
        assert result["ok"] and not any(row["available"] for row in result["rows"])
        assert set(bridge.watched_bindings) == {allowed}
        hass.states.async_set("sensor.private", "private value")
        hass.states.async_set(allowed, "on")
        async with asyncio.timeout(3):
            while not any(frame["type"] == "desktop_states" for frame in bridge.ws.frames):
                await asyncio.sleep(.02)
        row, = bridge.ws.frames[-1]["rows"]
        assert row["entity_id"] == allowed and row["available"] and row["state"] == "on"
    finally:
        await bridge.close()


async def test_template_receives_first_state_of_permitted_light(flow_hass, paired_entry):
    entity_id = "light.first_state"
    flow_hass.config_entries.async_update_entry(paired_entry, options={VIEW: [], CONTROL_ALL_LIGHTS: True})
    bridge = DesktopBridge(flow_hass, paired_entry, Socket())
    try:
        source = "{{ states('light.first_state') }}"
        result = await request(bridge, "subscribe", bindings=[{"template": source}])
        assert result["ok"] and not result["rows"][0]["available"]
        assert set(bridge.watched_bindings) == {entity_id}
        flow_hass.states.async_set(entity_id, "on")
        async with asyncio.timeout(3):
            while not any(frame["type"] == "desktop_states" for frame in bridge.ws.frames):
                await asyncio.sleep(.02)
        assert bridge.ws.frames[-1]["rows"][0]["state"] == "on"
    finally:
        await bridge.close()


async def test_default_pairing_tracks_the_installation_and_controls_supported_entities(flow_hass, paired_entry):
    hass = flow_hass
    registry = er.async_get(hass)
    office = registry.async_get_or_create("sensor", "example", "office")
    disabled = registry.async_get_or_create("sensor", "example", "disabled",
                                            disabled_by=er.RegistryEntryDisabler.USER)
    hass.states.async_set("light.ceiling", "on")
    hass.states.async_set("input_text.pin", "123456", {"mode": "password"})
    hass.services.async_register("light", "turn_off", lambda call: None)
    bridge = DesktopBridge(hass, paired_entry, Socket())
    with patch("custom_components.what.desktop_bridge.get_url", return_value="http://house.test:8123"):
        await bridge.start()
    assert bridge.ws.frames[0]["web_url"] == "http://house.test:8123"
    found = await request(bridge, "search")
    assert found["view_mode"] == "all"
    assert found["domains"] == ["input_text", "light", "sensor"]
    assert {r["entity_id"] for r in found["rows"]} == {"light.ceiling", "input_text.pin", office.entity_id}
    assert "123456" not in str(found)
    assert not (await request(bridge, "detail", binding={"entity_id": "input_text.pin"}, kind="history"))["ok"]
    row, = (await request(bridge, "search", domain="sensor"))["rows"]
    assert row["registry_id"] == office.id and not row["available"]
    assert not (await request(bridge, "search", domain={}))["ok"]
    assert (await request(bridge, "search", kind="control:light"))["total"] == 1
    assert (await request(bridge, "action", binding={"entity_id": "light.ceiling"}, action="light.turn_off"))["ok"]
    assert not (await request(bridge, "action", binding={"entity_id": "light.ceiling"}, action="homeassistant.restart"))["ok"]
    for entity_id in ("sensor.invented", disabled.entity_id):
        row, = (await request(bridge, "subscribe", bindings=[{"entity_id": entity_id}]))["rows"]
        assert not row["available"] and "domain" not in row
    hass.states.async_set("sensor.new_sensor", "6")
    row, = (await request(bridge, "search", query="new sensor", domain="sensor"))["rows"]
    assert row["entity_id"] == "sensor.new_sensor"
    sub = await request(bridge, "subscribe", bindings=[{"entity_id": "sensor.new_sensor"}])
    assert sub["rows"][0]["state"] == "6"
    hass.states.async_remove("sensor.new_sensor")
    await asyncio.sleep(.15)
    await hass.async_block_till_done()
    assert bridge.ws.frames[-1]["id"] == sub["id"] and not bridge.ws.frames[-1]["rows"][0]["available"]
    assert (await request(bridge, "search", query="new sensor"))["total"] == 0
    hass.config_entries.async_update_entry(paired_entry, options={VIEW_ALL: True, CONTROL: ["light.ceiling"]})
    row, = (await request(bridge, "search", kind="control:light"))["rows"]
    assert row["entity_id"] == "light.ceiling"
    assert (await request(bridge, "action", binding={"entity_id": "light.ceiling"}, action="light.turn_off"))["ok"]
    hass.config_entries.async_update_entry(paired_entry, options={VIEW_ALL: False, VIEW: [office.id]})
    restricted = await request(bridge, "search")
    assert restricted["view_mode"] == "selected" and restricted["domains"] == ["sensor"]
    assert restricted["shared_total"] == 1 and restricted["rows"][0]["registry_id"] == office.id
    await bridge.close()


async def test_access_mode_honours_visible_entities_and_legacy_empty_controls(flow_hass, paired_entry):
    hass = flow_hass
    a, b = "light.desk", "light.hall"
    for entity in (a, b):
        hass.states.async_set(entity, "off")
    calls = []

    @callback
    def on(call):
        calls.append(call.data["entity_id"])

    hass.services.async_register("light", "turn_on", on)
    bridge = DesktopBridge(hass, paired_entry, Socket())
    for options, visible, writable in (
        ({VIEW_ALL: True, CONTROL: []}, {a, b}, set()),
        ({VIEW: [], CONTROL: []}, set(), set()),
        ({DESKTOP_ACCESS: "control", VIEW_ALL: False, VIEW: [a], CONTROL: [b]}, {a}, {a}),
        ({DESKTOP_ACCESS: "selected", VIEW_ALL: True, CONTROL: [b]}, {a, b}, {b}),
        ({DESKTOP_ACCESS: "invalid", VIEW_ALL: True, CONTROL_ALL_LIGHTS: True}, {a, b}, set()),
    ):
        hass.config_entries.async_update_entry(paired_entry, options=options)
        rows = (await request(bridge, "search"))["rows"]
        assert {row["entity_id"] for row in rows} == visible
        assert {row["entity_id"] for row in rows if row["actions"]} == writable
        for entity in (a, b):
            result = await request(bridge, "action", binding={"entity_id": entity}, action="light.turn_on")
            assert result["ok"] == (entity in writable)
    assert calls == [a, b]
    await bridge.close()


async def second_home(tmp_path):
    other = HomeAssistant(str(tmp_path / "other"))
    other.config_entries = ConfigEntries(other, {})
    await other.config_entries.async_initialize()
    dr.async_setup(other)
    await dr.async_load(other, load_empty=True)
    await er.async_load(other, load_empty=True)
    return other


async def test_same_entity_id_in_two_home_assistant_installations(flow_hass, paired_entry, tmp_path):
    other = await second_home(tmp_path)
    first = DesktopBridge(flow_hass, paired_entry, Socket())
    second = DesktopBridge(other, SimpleNamespace(options={DESKTOP_ACCESS: "view"}), Socket())
    entity = "light.lounge"
    calls = []

    @callback
    def record(call):
        calls.append(call.hass)

    try:
        for hass, state in ((flow_hass, "on"), (other, "off")):
            hass.states.async_set(entity, state)
            hass.services.async_register("light", "turn_on", record)
        binding = {"entity_id": entity}
        for bridge, state, can_control in ((first, "on", True), (second, "off", False)):
            row, = (await request(bridge, "subscribe", bindings=[binding]))["rows"]
            assert row["state"] == state and bool(row["actions"]) == can_control
            result = await request(bridge, "action", binding=binding, action="light.turn_on")
            assert result["ok"] == can_control
        assert calls == [flow_hass]
    finally:
        await first.close()
        await second.close()
        await other.async_stop()


async def test_all_lights_grant_is_live_and_scoped_to_one_pc(flow_hass, paired_entry):
    hass = flow_hass
    bridge = DesktopBridge(hass, paired_entry, Socket())
    other = DesktopBridge(hass, SimpleNamespace(options={DESKTOP_ACCESS: "view"}), Socket())
    registry = er.async_get(hass)
    disabled = registry.async_get_or_create("light", "example", "disabled", disabled_by=er.RegistryEntryDisabler.USER)
    lamp = registry.async_get_or_create("light", "example", "lamp")
    calls = []

    @callback
    def record(call):
        calls.append(call.data["entity_id"])

    for domain in ("light", "switch"):
        hass.services.async_register(domain, "turn_on", record)
    for entity_id in (lamp.entity_id, disabled.entity_id, "switch.outlet"):
        hass.states.async_set(entity_id, "off")
    hass.config_entries.async_update_entry(paired_entry, options={VIEW_ALL: False, CONTROL_ALL_LIGHTS: True})
    hass.states.async_set("light.new", "on")
    rows = (await request(bridge, "search", kind="control:light"))["rows"]
    assert {row["entity_id"] for row in rows} == {lamp.entity_id, "light.new"}
    assert (await request(bridge, "search"))["shared_total"] == 2
    binding = {"registry_id": lamp.id, "entity_id": lamp.entity_id}
    row, = (await request(bridge, "subscribe", bindings=[binding]))["rows"]
    assert row["state"] == "off" and row["actions"]
    assert (await request(bridge, "action", binding=binding, action="light.turn_on"))["ok"]
    assert (await request(bridge, "action", binding={"entity_id": "light.new"}, action="light.turn_on"))["ok"]
    assert not (await request(other, "action", binding=binding, action="light.turn_on"))["ok"]
    for entity_id in (disabled.entity_id, "light.missing", "switch.outlet"):
        domain = entity_id.split(".")[0]
        assert not (await request(bridge, "action", binding={"entity_id": entity_id}, action=domain + ".turn_on"))["ok"]
    hass.config_entries.async_update_entry(paired_entry, options={VIEW_ALL: False, CONTROL: [lamp.id]})
    remaining, = (await request(bridge, "search", kind="control:light"))["rows"]
    assert remaining["registry_id"] == lamp.id
    assert not (await request(bridge, "action", binding={"entity_id": "light.new"}, action="light.turn_on"))["ok"]
    assert calls == [lamp.entity_id, "light.new"]
    await bridge.close()
    await other.close()


async def test_light_widget_validates_live_capabilities_and_targets(flow_hass, paired_entry):
    hass = flow_hass
    bridge = DesktopBridge(hass, paired_entry, Socket())
    lamp = {"entity_id": "light.desk"}
    calls = []

    @callback
    def record(call):
        calls.append((call.service, call.data))

    for service in ("turn_on", "turn_off", "toggle"):
        hass.services.async_register("light", service, record)
    hass.config_entries.async_update_entry(paired_entry, options={CONTROL: ["light.desk"]})
    attrs = {"supported_color_modes": ["hs", "color_temp"], "min_color_temp_kelvin": 2750,
             "max_color_temp_kelvin": 5200, "supported_features": 4, "effect_list": ["Pulse", "Calm"]}
    hass.states.async_set("light.desk", "off", attrs)
    row, = (await request(bridge, "subscribe", bindings=[lamp]))["rows"]
    actions = {a["id"]: a["fields"] for a in row["actions"]}
    assert actions.keys() == {"light.turn_off", "light.turn_on", "light.toggle", "light.set_effect"}
    fields = {f["name"]: f for f in actions["light.turn_on"]}
    assert fields.keys() == {"brightness_pct", "color_temp_kelvin", "rgb_color"}
    assert all(not f["required"] for f in fields.values())
    assert (fields["color_temp_kelvin"]["min"], fields["color_temp_kelvin"]["max"]) == (2750, 5200)
    assert actions["light.set_effect"][0]["options"] == ["Pulse", "Calm"]

    async def send(action, data):
        return (await request(bridge, "action", binding=lamp, action="light." + action, data=data))["ok"]

    assert await send("turn_on", {"brightness_pct": 61, "color_temp_kelvin": 3200})
    assert await send("turn_on", {"rgb_color": [255, 0, 56]})
    assert await send("set_effect", {"effect": "Calm"})
    assert calls[-1] == ("turn_on", {"entity_id": "light.desk", "effect": "Calm"})
    assert not await send("set_effect", {"effect": "Missing"})
    assert not await send("turn_on", {"color_temp_kelvin": 5300})
    assert not await send("turn_on", {"color_temp_kelvin": 3200, "rgb_color": [0, 0, 0]})
    assert not await send("turn_on", {"rgb_color": [True, 0, 0]})
    assert not await send("set_effect", {"effect": "Calm", "entity_id": "light.other"})
    hass.states.async_set("light.desk", "on", {**attrs, "effect": "Calm", "effect_list": ["Pulse"]})
    assert not await send("set_effect", {"effect": "Calm"})
    current = bridge.catalog.row(lamp)
    assert current["attributes"]["effect"] == "Calm"
    hass.states.async_set("light.desk", "off", {"supported_color_modes": ["onoff"], "effect_list": ["Pulse"]})
    assert not await send("turn_on", {"brightness_pct": 10})
    assert not await send("set_effect", {"effect": "Pulse"})
    assert await send("turn_off", {})
    assert len(calls) == 4
    await bridge.close()


async def test_action_state_is_prompt_when_idle_and_batches_the_latest_reading(flow_hass, paired_entry):
    hass = flow_hass
    lamp, other = "light.desk", "sensor.outside"
    hass.states.async_set(lamp, "off")
    hass.states.async_set(other, "10")

    @callback
    def switch_on(call):
        hass.states.async_set(lamp, "on", {"brightness": 25})

    hass.services.async_register("light", "turn_on", switch_on)
    bridge = DesktopBridge(hass, paired_entry, Socket())
    try:
        await request(bridge, "subscribe", bindings=[{"entity_id": lamp}, {"entity_id": other}])
        with patch.object(bridge, "_safe_row", wraps=bridge._safe_row) as build_row:
            reply = await request(bridge, "action", binding={"entity_id": lamp}, action="light.turn_on")
            assert reply["ok"]
            # Drain ready callbacks only. An unconditional 100 ms debounce would
            # still show the old state after the action response.
            for _ in range(5):
                await asyncio.sleep(0)
            updates = [f["rows"] for f in bridge.ws.frames if f["type"] == "desktop_states"]
            assert [rows[0]["state"] for rows in updates] == ["on"]
            build_row.assert_called_once_with({"entity_id": lamp})

            hass.states.async_set(lamp, "on", {"brightness": 40})
            hass.states.async_set(lamp, "on", {"brightness": 80})
            await asyncio.sleep(.15)
            await hass.async_block_till_done()
            updates = [f["rows"] for f in bridge.ws.frames if f["type"] == "desktop_states"]
            assert [rows[0]["attributes"]["brightness"] for rows in updates] == [25, 80]
            assert build_row.call_count == 2
    finally:
        await bridge.close()


async def test_replacement_subscription_survives_full_read_queue(flow_hass, paired_entry):
    bridge = DesktopBridge(flow_hass, paired_entry, Socket())
    wait = asyncio.Event()
    try:
        for _ in range(12):
            bridge._track(wait.wait())
        flow_hass.states.async_set("sensor.desk", "21")
        identifier = uuid.uuid4().hex
        await bridge.submit({"id": identifier, "op": "subscribe", "bindings": [{"entity_id": "sensor.desk"}]})
        async with asyncio.timeout(3):
            while not bridge.ws.frames:
                await asyncio.sleep(0)
        assert bridge.ws.frames[0]["id"] == identifier
        assert bridge.ws.frames[0]["rows"][0]["state"] == "21"
    finally:
        wait.set()
        await bridge.close()


async def test_full_read_queue_rejects_action_and_accepts_cancel(flow_hass, paired_entry):
    bridge = DesktopBridge(flow_hass, paired_entry, Socket())
    wait = asyncio.Event()
    reads = [uuid.uuid4().hex for _ in range(12)]
    async def slow_search(*_args):
        await wait.wait()

    try:
        with patch.object(bridge.catalog, "search", side_effect=slow_search):
            for identifier in reads:
                await bridge.submit({"id": identifier, "op": "search", "query": ""})
            await asyncio.sleep(0)
            assert len(bridge.cancelable) == 12
            action = uuid.uuid4().hex
            with patch.object(bridge, "_action") as run:
                await bridge.submit({"id": action, "op": "action"})
                assert bridge.ws.frames[-1]["id"] == action
                assert not bridge.ws.frames[-1]["ok"] and "was not run" in bridge.ws.frames[-1]["message"]
                run.assert_not_called()
            bridge.recent.extend([flow_hass.loop.time()] * 40)
            cancel = uuid.uuid4().hex
            await bridge.submit({"id": cancel, "op": "cancel", "target": reads[0]})
            assert bridge.ws.frames[-1]["id"] == cancel and bridge.ws.frames[-1]["ok"]
            await asyncio.gather(bridge.cancelable[reads[0]], return_exceptions=True)
            assert reads[0] not in bridge.cancelable
    finally:
        await bridge.close()


@pytest.mark.parametrize("current_state", ["available", "unavailable"])
async def test_history_preview_uses_each_recorded_unit(flow_hass, paired_entry, current_state):
    entity_id = "sensor.history_fixture"
    records = []
    for value, attrs in (("32", {"unit_of_measurement": "°F", "private_note": "omit"}),
                         ("unknown", {}), ("0", {"unit_of_measurement": "°C"}), ("42", {})):
        flow_hass.states.async_set(entity_id, value, attrs)
        records.append(flow_hass.states.get(entity_id))
    if current_state == "unavailable":
        flow_hass.states.async_set(entity_id, "unavailable")
    bridge = DesktopBridge(flow_hass, paired_entry, Socket())
    try:
        recorder = SimpleNamespace(async_add_executor_job=flow_hass.async_add_executor_job)
        with patch("homeassistant.components.recorder.get_instance", return_value=recorder), \
             patch("homeassistant.components.recorder.history.get_significant_states",
                   return_value={entity_id: records}) as fetch:
            reply = await request(bridge, "detail", binding={"entity_id": entity_id}, kind="history")
        assert reply["ok"], reply
        assert fetch.call_args.kwargs["no_attributes"] is False
        assert reply["data"]["points"] == [
            {"time": records[0].last_updated.isoformat(), "value": 32, "unit": "°F"},
            {"time": records[1].last_updated.isoformat(), "value": None},
            {"time": records[2].last_updated.isoformat(), "value": 0, "unit": "°C", "break_before": True},
            {"time": records[3].last_updated.isoformat(), "value": 42},
        ]
        begin, end = fetch.call_args.args[1:3]
        assert reply["data"]["start"] == begin.isoformat() and reply["data"]["end"] == end.isoformat()
        assert (end - begin).total_seconds() == 3600
    finally:
        await bridge.close()


async def test_recorder_history_rechecks_grant_during_current_outage(flow_hass, paired_entry):
    entity_id = "sensor.offline"
    flow_hass.states.async_set(entity_id, "unavailable")
    flow_hass.config_entries.async_update_entry(paired_entry, options={VIEW: [entity_id]})
    bridge = DesktopBridge(flow_hass, paired_entry, Socket())

    async def revoke(*args):
        flow_hass.config_entries.async_update_entry(paired_entry, options={VIEW_ALL: False})
        return {"points": [{"value": 8654}]}

    try:
        with patch("custom_components.what.desktop_bridge.detail", side_effect=revoke) as fetch:
            reply = await request(bridge, "detail", binding={"entity_id": entity_id}, kind="history")
            fetch.assert_awaited_once()
            assert not reply["ok"] and "data" not in reply
    finally:
        await bridge.close()


async def test_history_window_statistics_and_safe_attribute(flow_hass, paired_entry):
    hass = flow_hass
    entity = "sensor.graph_fixture"
    hass.states.async_set(entity, "32", {"temperature": 21.5, "private": 998})
    bridge = DesktopBridge(hass, paired_entry, Socket())
    binding = {"entity_id": entity}
    try:
        recorder = SimpleNamespace(async_add_executor_job=hass.async_add_executor_job)
        with patch("homeassistant.components.recorder.get_instance", return_value=recorder), \
             patch("homeassistant.components.recorder.history.get_significant_states",
                   return_value={entity: [hass.states.get(entity)]}) as fetch:
            for options in ({"sample_limit": 9999}, {"hours": -2}, {"hours": True}, {"hours": 25},
                            {"attribute": "private"}, {"period": "week", "stat_types": ["invalid"]},
                            {"hours": 8784, "period": "5minute"}, {"buckets": 121}, {"buckets": True},
                            {"buckets": 10, "aggregate_func": "unknown"}, {"buckets": 3, "period": "day"},
                            {"state_map": ["on"] * 129}, {"state_map": ["x" * 129]}, {"state_map": "on"},
                            {"state_map": [123]}, {"state_map": ["off"], "buckets": 3},
                            {"state_map": ["off"], "period": "hour"}, {"attribute": "current_humidity"}):
                reply = await request(bridge, "detail", binding=binding, kind="history", **options)
                assert not reply["ok"] and "data" not in reply
            fetch.assert_not_called()
            reply = await request(bridge, "detail", binding=binding, kind="history", hours=6,
                                  sample_limit=360, attribute="temperature")
            assert reply["ok"] and reply["data"]["attribute"] == "temperature"
            assert reply["data"]["points"][0]["value"] == 21.5
            begin, end = fetch.call_args.args[1:3]
            assert (end - begin).total_seconds() == 21600
        rows = [{"start": 1700000000, "end": 1700000000 + 23 * 3600,
                 "mean": 13, "min": 10, "max": 17, "sum": 30}]
        with patch("homeassistant.components.recorder.get_instance", return_value=recorder), \
             patch("homeassistant.components.recorder.statistics.get_metadata", return_value={
                 entity: (1, {"unit_class": "temperature", "unit_of_measurement": "°C"}),
             }) as metadata, \
             patch("homeassistant.components.recorder.statistics.statistics_during_period",
                   return_value={entity: rows}) as fetch_stats:
            reply = await request(bridge, "detail", binding=binding, kind="history", hours=720,
                                  period="day", stat_types=["mean", "min", "max"])
            assert reply["ok"], reply
            metadata.assert_called_once_with(hass, statistic_ids={entity})
            assert fetch_stats.call_args.args[3] == {entity}
            assert fetch_stats.call_args.args[5] == {"temperature": "°C"}
            assert reply["data"]["points"][0]["unit"] == "°C"
            assert reply["data"]["points"][0]["duration_ms"] == 23 * 3600 * 1000
            assert reply["data"]["points"][0]["stats"] == {"mean": 13, "min": 10, "max": 17}
            rows[:] = [{"start": 1700000000 + i * 3600, "end": 1700000000 + (i + 1) * 3600,
                        "mean": None if i == 1 else 10, "max": 15} for i in range(3)]
            reply = await request(bridge, "detail", binding=binding, kind="history", hours=3,
                                  period="hour", sample_limit=2, stat_types=["mean", "max"])
            assert reply["ok"], reply
            points = reply["data"]["points"]
            assert len(points) == 2
            assert points[1]["break_stats"] == ["mean"] and "break_before" not in points[1]
    finally:
        await bridge.close()


async def test_history_aggregate_preserves_peaks_gaps_and_bounds(flow_hass, paired_entry):
    entity = "sensor.dense_cpu"
    bridge = DesktopBridge(flow_hass, paired_entry, Socket())
    points = []
    for index in range(240):
        state = "unavailable" if index in (120, 121) else "92" if index == 34 else "34"
        flow_hass.states.async_set(entity, state, {"unit_of_measurement": "°C", "index": index})
        points.append(flow_hass.states.get(entity))
    try:
        recorder = SimpleNamespace(async_add_executor_job=flow_hass.async_add_executor_job)
        with patch("homeassistant.components.recorder.get_instance", return_value=recorder), \
             patch("homeassistant.components.recorder.history.get_significant_states",
                   return_value={entity: points}):
            result = await request(bridge, "detail", binding={"entity_id": entity}, kind="history",
                                   hours=1, buckets=30, sample_limit=120, aggregate_func="max")
            assert result["ok"], result
            assert result["data"]["aggregate_func"] == "max"
            rows = result["data"]["points"]
            assert [row["value"] for row in rows] == [92, 34]
            assert rows[-1]["break_before"] and rows[0]["unit"] == "°C"
    finally:
        await bridge.close()


async def test_history_worker_uses_recorder_statistics_units(flow_hass, paired_entry):
    """Exercise the real recorder's unit conversion and offline fallback on temporary SQLite."""
    from datetime import timedelta

    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.models import StatisticMeanType
    from homeassistant.components.recorder.statistics import async_import_statistics
    from homeassistant.helpers.recorder import async_initialize_recorder
    from homeassistant.setup import async_setup_component
    from homeassistant.util import dt as dt_util

    hass = flow_hass
    hass.config.skip_pip = True
    async_initialize_recorder(hass)
    assert await async_setup_component(hass, "recorder", {"recorder": {"commit_interval": 0}})
    await hass.async_start()
    entity = "sensor.cpu_margin"
    binding = {"entity_id": entity}
    bridge = DesktopBridge(hass, paired_entry, Socket())
    try:
        stamp = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=2)
        hass.states.async_set(entity, "18", {"unit_of_measurement": "°F", "device_class": "temperature_delta"})
        async_import_statistics(hass, {
            "statistic_id": entity, "source": "recorder", "name": None,
            "mean_type": StatisticMeanType.ARITHMETIC, "has_sum": False,
            "unit_class": "temperature_delta", "unit_of_measurement": "°C",
        }, [{"start": stamp, "mean": 10, "min": 9, "max": 11}])
        await asyncio.wait_for(get_instance(hass).async_block_till_done(), 5)
        for unit, value in (("°F", 18), ("°C", 10)):
            # The requested window overlaps only the second half of the
            # previous hour. Keep the bar's true start for clipping.
            with patch("custom_components.what.desktop_details.dt_util", wraps=dt_util) as clock:
                clock.utcnow.return_value = stamp + timedelta(hours=1, minutes=30)
                result = await request(bridge, "detail", binding=binding, kind="history", period="hour")
            assert result["ok"], result
            point, = result["data"]["points"]
            assert point["time"] == stamp.isoformat() and point["duration_ms"] == 3_600_000
            assert result["data"]["start"] == (stamp + timedelta(minutes=30)).isoformat()
            assert point["value"] == pytest.approx(value)
            assert point["unit"] == unit and point["temperature_delta"] is True
            hass.states.async_set(entity, "unavailable")
    finally:
        await bridge.close()


async def test_history_state_map_matches_only_selected_labels_and_keeps_outages(flow_hass, paired_entry):
    entity = "sensor.operating_mode"
    bridge = DesktopBridge(flow_hass, paired_entry, Socket())
    records = []
    for value in ("Idle", "unmapped", "Working", "unknown", "04", "7"):
        flow_hass.states.async_set(entity, value)
        records.append(flow_hass.states.get(entity))
    try:
        recorder = SimpleNamespace(async_add_executor_job=flow_hass.async_add_executor_job)
        with patch("homeassistant.components.recorder.get_instance", return_value=recorder), \
             patch("homeassistant.components.recorder.history.get_significant_states", return_value={entity: records}):
            result = await request(bridge, "detail", binding={"entity_id": entity}, kind="history",
                                   state_map=["Idle", "Working", "unknown", "04"])
            assert result["ok"], result
            points = result["data"]["points"]
            assert [p["value"] for p in points] == ["Idle", None, "Working", None, "04", 7]
            assert points[2]["break_before"] and points[4]["break_before"]
            assert "unmapped" not in json.dumps(result)
    finally:
        await bridge.close()


@pytest.mark.parametrize("entity", ["light.hall", "fan.office", "switch.pump"])
async def test_history_on_off_matches_live_graph_across_domains(flow_hass, paired_entry, entity):
    bridge = DesktopBridge(flow_hass, paired_entry, Socket())
    records = []
    for value in ("on", "unavailable", "off"):
        flow_hass.states.async_set(entity, value)
        records.append(flow_hass.states.get(entity))
    try:
        recorder = SimpleNamespace(async_add_executor_job=flow_hass.async_add_executor_job)
        with patch("homeassistant.components.recorder.get_instance", return_value=recorder), \
             patch("homeassistant.components.recorder.history.get_significant_states", return_value={entity: records}):
            for labels, expected in (([], [1, None, 0]), (["on"], ["on", None, 0])):
                result = await request(bridge, "detail", binding={"entity_id": entity}, kind="history",
                                       state_map=labels)
                assert result["ok"], result
                points = result["data"]["points"]
                assert [p["value"] for p in points] == expected
                assert points[-1]["break_before"]
    finally:
        await bridge.close()


async def test_history_state_map_binary_and_domain_attributes(flow_hass, paired_entry):
    bridge = DesktopBridge(flow_hass, paired_entry, Socket())
    records = {"switch.pump": [], "climate.hall": [], "media_player.desk": []}
    for value in ("on", "off"):
        flow_hass.states.async_set("switch.pump", value)
        records["switch.pump"].append(flow_hass.states.get("switch.pump"))
    flow_hass.states.async_set("climate.hall", "heat", {"current_humidity": 40})
    records["climate.hall"].append(flow_hass.states.get("climate.hall"))
    flow_hass.states.async_set("media_player.desk", "playing", {"is_volume_muted": True})
    records["media_player.desk"].append(flow_hass.states.get("media_player.desk"))
    try:
        recorder = SimpleNamespace(async_add_executor_job=flow_hass.async_add_executor_job)
        with patch("homeassistant.components.recorder.get_instance", return_value=recorder), \
             patch("homeassistant.components.recorder.history.get_significant_states", return_value=records):
            for labels, expected in (([], [1, 0]), (["on", "off"], ["on", "off"]), (["on"], ["on", 0])):
                result = await request(bridge, "detail", binding={"entity_id": "switch.pump"},
                                       kind="history", state_map=labels)
                assert [p["value"] for p in result["data"]["points"]] == expected
            result = await request(bridge, "detail", binding={"entity_id": "climate.hall"},
                                   kind="history", attribute="current_humidity")
            assert [p["value"] for p in result["data"]["points"]] == [40]
            result = await request(bridge, "detail", binding={"entity_id": "media_player.desk"},
                                   kind="history", attribute="is_volume_muted", state_map=["true", "false"])
            assert [p["value"] for p in result["data"]["points"]] == ["true"]
    finally:
        await bridge.close()


async def test_history_long_mapped_labels_fit_one_frame_and_keep_gaps(flow_hass, paired_entry):
    entity = "sensor.mode"
    label = "運" * 128
    records = []
    for i in range(720):
        flow_hass.states.async_set(entity, "unavailable" if i == 1 else label, {"sequence": i})
        records.append(flow_hass.states.get(entity))
    bridge = DesktopBridge(flow_hass, paired_entry, Socket())
    try:
        recorder = SimpleNamespace(async_add_executor_job=flow_hass.async_add_executor_job)
        with patch("homeassistant.components.recorder.get_instance", return_value=recorder), \
             patch("homeassistant.components.recorder.history.get_significant_states", return_value={entity: records}):
            result = await request(bridge, "detail", binding={"entity_id": entity}, kind="history",
                                   sample_limit=720, state_map=[label])
            assert result["ok"], result
            assert len(json.dumps(result)) < 512 * 1024
            points = result["data"]["points"]
            assert 2 < len(points) < 720
            assert points[0]["value"] == points[-1]["value"] == label
            assert next(p for p in points[1:] if p["value"] is not None)["break_before"]
    finally:
        await bridge.close()


async def test_bucket_history_keeps_a_final_outage_before_live_recovery(flow_hass, paired_entry):
    """A new live point after the recorder reply must start a fresh line."""
    entity = "sensor.outages"
    records = []
    for index, value in enumerate(("12", "unknown", "14", "unavailable", "unavailable")):
        flow_hass.states.async_set(entity, value, {"sample": index})
        records.append(flow_hass.states.get(entity))
    bridge = DesktopBridge(flow_hass, paired_entry, Socket())
    try:
        recorder = SimpleNamespace(async_add_executor_job=flow_hass.async_add_executor_job)
        with patch("homeassistant.components.recorder.get_instance", return_value=recorder), \
             patch("homeassistant.components.recorder.history.get_significant_states", return_value={entity: records}):
            for limit in (2, 3):
                result = await request(bridge, "detail", binding={"entity_id": entity}, kind="history",
                                       buckets=2, sample_limit=limit)
                assert result["ok"], result
                points = result["data"]["points"]
                assert len(points) == limit
                assert points[-1] == {"time": records[3].last_updated.isoformat(), "value": None}
                if limit == 3:
                    assert points[1]["break_before"] is True
    finally:
        await bridge.close()


@pytest.mark.parametrize("domain", ["text", "input_text"])
async def test_history_omits_previously_masked_values(flow_hass, paired_entry, domain):
    entity = f"{domain}.public_now"
    bridge = DesktopBridge(flow_hass, paired_entry, Socket())
    records = []
    for mode, value in (("text", "1"), ("password", "4608"), (None, "7241"), ("text", "2")):
        attributes = {"min": int(value)}
        if mode:
            attributes["mode"] = mode
        flow_hass.states.async_set(entity, value, attributes)
        records.append(flow_hass.states.get(entity))
    try:
        recorder = SimpleNamespace(async_add_executor_job=flow_hass.async_add_executor_job)
        with patch("homeassistant.components.recorder.get_instance", return_value=recorder), \
             patch("homeassistant.components.recorder.history.get_significant_states", return_value={entity: records}):
            for options in ({}, {"attribute": "min", "buckets": 2, "aggregate_func": "max"},
                            {"state_map": ["4608", "7241"]}):
                reply = await request(bridge, "detail", binding={"entity_id": entity}, kind="history", **options)
                assert reply["ok"], reply
                points = reply["data"]["points"]
                assert [p["value"] for p in points if p["value"] is not None] == [1, 2]
                assert points[-1]["break_before"] is True
    finally:
        await bridge.close()


async def test_history_bucketed_temperature_changes_use_relative_units(flow_hass):
    from custom_components.what.desktop_details import _history_options, _history_points

    entity = "sensor.ambient_temperature"
    records = []
    for value in ["68", "50"]:
        flow_hass.states.async_set(entity, value, {"unit_of_measurement": "°F"})
        records.append(flow_hass.states.get(entity))
    with patch("homeassistant.components.recorder.history.get_significant_states", return_value={entity: records}):
        for mode, value in (("diff", -18), ("delta", 18), ("avg", 59)):
            options = _history_options({"buckets": 2, "aggregate_func": mode})
            result = await flow_hass.async_add_executor_job(_history_points, flow_hass, entity, options)
            point, = result["points"]
            assert point["value"] == value
            assert point.get("temperature_delta", False) is (mode != "avg")


async def test_history_preserves_temperature_differences(flow_hass):
    from custom_components.what.desktop_details import _history_points

    entity_id = "sensor.distance_to_tjmax"
    records = []
    for value, unit, kind in [(20, "°C", "temperature_delta"), (36, "°F", "temperature_delta"),
                              (36, "°F", "temperature")]:
        flow_hass.states.async_set(entity_id, str(value), {"unit_of_measurement": unit, "device_class": kind})
        records.append(flow_hass.states.get(entity_id))
    with patch("homeassistant.components.recorder.history.get_significant_states", return_value={entity_id: records}):
        result = await flow_hass.async_add_executor_job(_history_points, flow_hass, entity_id)
    assert [point.get("temperature_delta", False) for point in result["points"]] == [True, True, False]


@pytest.mark.parametrize("states,expected", [
    (["unknown", "7", "unavailable"], [7, None]),
    (["unavailable", "7", "unknown", "unavailable", "12"], [7, 12]),
    (["1", "unknown", "unknown", "7", "unavailable", "12"], [1, 7, 12]),
    (["unknown", "unknown", "unavailable"], []),
])
async def test_sparse_history_keeps_readings_between_outages(flow_hass, states, expected):
    from custom_components.what.desktop_details import _history_options, _history_points

    entity = "sensor.sparse_history"
    records = []
    for index, state in enumerate(states):
        flow_hass.states.async_set(entity, state, {"sequence": index})
        records.append(flow_hass.states.get(entity))
    options = _history_options({"sample_limit": max(2, len(expected))})
    with patch("homeassistant.components.recorder.history.get_significant_states", return_value={entity: records}):
        result = await flow_hass.async_add_executor_job(_history_points, flow_hass, entity, options)
    points = result["points"]
    assert [point["value"] for point in points] == expected
    for point in points:
        if point["value"] in (7, 12):
            assert point["break_before"] is True


async def test_history_downsampling_preserves_an_outage_between_retained_samples(flow_hass):
    from custom_components.what.desktop_details import _history_points

    entity_id = "sensor.dense_history"
    records = []
    for index in range(241):
        flow_hass.states.async_set(entity_id, "unavailable" if index == 1 else str(index))
        records.append(flow_hass.states.get(entity_id))
    with patch("homeassistant.components.recorder.history.get_significant_states", return_value={entity_id: records}):
        result = await flow_hass.async_add_executor_job(_history_points, flow_hass, entity_id)
    points = result["points"]
    assert len(points) == 120
    assert points[0]["value"] == 0 and points[-1]["value"] == 240
    assert points[1]["value"] == 2 and points[1]["break_before"] is True


async def test_local_reading_origin_is_registry_scoped_and_permission_checked(flow_hass, paired_entry):
    hass = flow_hass
    registry = er.async_get(hass)
    reading = "cpu_0"
    pc = paired_entry.unique_id
    paired_entry.runtime_data = SimpleNamespace(readings={reading: {"id": reading}})
    local = registry.async_get_or_create("sensor", "what", f"{pc}_{reading}", config_entry=paired_entry)
    other = registry.async_get_or_create("sensor", "what", f"other_{reading}")
    foreign = registry.async_get_or_create("sensor", "other", f"{pc}_{reading}")
    for item in (local, other, foreign):
        hass.states.async_set(item.entity_id, "40")
    bridge = DesktopBridge(hass, paired_entry, Socket())
    try:
        bindings = [{"registry_id": item.id, "entity_id": item.entity_id, "prefer_local": True}
                    for item in (local, other, foreign)]
        first = await request(bridge, "subscribe", bindings=bindings)
        hot, *remote = first["rows"]
        assert (hot["local_pc"], hot["local_reading_id"]) == (pc, reading)
        assert "state" not in hot and local.entity_id not in bridge.watched_bindings
        assert all(row["state"] == "40" and "local_reading_id" not in row for row in remote)
        assert set(bridge.watched_bindings) == {other.entity_id, foreign.entity_id}
        registry.async_update_entity(local.entity_id, new_entity_id="sensor.renamed_local")
        await hass.async_block_till_done()
        assert bridge._watch()[0]["entity_id"] == "sensor.renamed_local"
        hass.config_entries.async_update_entry(paired_entry, options={VIEW_ALL: False, VIEW: []})
        await hass.async_block_till_done()
        revoked = (await request(bridge, "subscribe", bindings=bindings))["rows"][0]
        assert not revoked["available"] and "local_reading_id" not in revoked
    finally:
        await bridge.close()


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("scenario", ["first", "replacement", "reconnect", "update"])
async def test_large_selector_never_disrupts_other_widgets(flow_hass, paired_entry, reverse, scenario):
    from custom_components.what.mqtt_transport import decode, encode

    hass = flow_hass
    choice, ordinary = "input_select.choices", "sensor.office"
    hass.services.async_register("input_select", "select_option", lambda call: None)

    def set_options(value):
        options = [value * 220 + str(i) for i in range(256)]
        hass.states.async_set(choice, options[0], {"options": options})
        return options

    options = set_options("😀" if scenario == "first" else "自")
    hass.states.async_set(ordinary, "42")
    await hass.async_block_till_done()
    bridge = DesktopBridge(hass, paired_entry, Socket())
    bindings = [{"entity_id": choice}, {"entity_id": ordinary}]
    if reverse:
        bindings.reverse()

    async def wait_for_state(entity_id, state):
        async with asyncio.timeout(3):
            while True:
                for frame in bridge.ws.frames:
                    if frame["type"] != "desktop_states" or frame["id"] != bridge.subscription_id:
                        continue
                    for row in frame["rows"]:
                        if row["entity_id"] == entity_id and row["state"] == state:
                            return row
                await asyncio.sleep(.01)

    try:
        if scenario != "first":
            # Dropping the redundant attribute copy preserves every action option.
            original = bridge.catalog.row(bindings[int(reverse)])
            assert len(json.dumps(original).encode()) > 500_000
            result = await request(bridge, "subscribe", bindings=bindings)
            assert result["ok"] and result["snapshot_complete"]
            assert result["rows"][int(reverse)]["actions"][0]["fields"][0]["options"] == options
            if scenario == "reconnect":
                await bridge.close()
                bridge = DesktopBridge(hass, paired_entry, Socket())
            set_options("😀")
        if scenario == "update":
            oversized = await wait_for_state(choice, "unavailable")
        else:
            result = await request(bridge, "subscribe", bindings=bindings)
            assert result["ok"] and result["snapshot_complete"]
            oversized = result["rows"][int(reverse)]
        assert bridge.subscription_id == result["id"]
        assert result["rows"][int(not reverse)]["state"] == "42"
        assert oversized["entity_id"] == choice and choice in oversized["message"]
        assert not oversized["available"] and not oversized["actions"] and not oversized["attributes"]
        assert set(bridge.watched_bindings) == {choice, ordinary}
        # Malformed requests still leave the current subscription intact.
        rejected = await request(bridge, "subscribe", bindings=[{"entity_id": 42}])
        assert not rejected["ok"] and bridge.subscription_id == result["id"]
        hass.states.async_set(ordinary, "52")
        assert (await wait_for_state(ordinary, "52"))["available"]
        recovered = set_options("x")
        row = await wait_for_state(choice, recovered[0])
        assert row["available"] and row["actions"][0]["fields"][0]["options"] == recovered
        for seq, frame in enumerate(bridge.ws.frames):
            assert len(json.dumps(frame).encode()) <= 500_000
            assert decode("test", "ha", encode("test", "ha", "e", "s", seq, frame))[1] == frame
    finally:
        await bridge.close()


async def test_change_during_chunked_snapshot_arrives_after_initial_values(flow_hass, paired_entry):
    hass = flow_hass
    lamp, other = "light.desk", "sensor.outside"
    hass.states.async_set(other, "10")
    hass.states.async_set(lamp, "off")
    first_chunk, release = asyncio.Event(), asyncio.Event()

    class SlowSocket(Socket):
        async def send_json(self, frame):
            await super().send_json(frame)
            if frame["type"] == "desktop_result":
                first_chunk.set()
                await release.wait()

    bridge = DesktopBridge(hass, paired_entry, SlowSocket())
    def chunks(rows, **kwargs):
        return ([row] for row in rows)

    try:
        with patch.object(bridge, "_chunks", chunks):
            await bridge.submit({"id": uuid.uuid4().hex, "op": "subscribe",
                                 "bindings": [{"entity_id": other}, {"entity_id": lamp}]})
            async with asyncio.timeout(2):
                await first_chunk.wait()
                hass.states.async_set(lamp, "on")
                for _ in range(5):
                    await asyncio.sleep(0)
                release.set()
                while len(bridge.ws.frames) < 3:
                    await asyncio.sleep(0)
        assert [f["rows"][0]["state"] for f in bridge.ws.frames] == ["10", "off", "on"]
        assert [f.get("snapshot_complete") for f in bridge.ws.frames] == [False, True, None]
    finally:
        release.set()
        await bridge.close()


async def test_light_group_exports_its_own_capabilities_independently_of_permission(flow_hass, paired_entry):
    hass = flow_hass
    registry = er.async_get(hass)
    lamp = registry.async_get_or_create("light", "group", "desk_group", capabilities={
        "supported_color_modes": frozenset({ColorMode.HS, ColorMode.XY, ColorMode.COLOR_TEMP}),
        "min_color_temp_kelvin": 2127, "max_color_temp_kelvin": 6535, "effect_list": ["Calm"],
        "private": "private-metadata"}, supported_features=LightEntityFeature.EFFECT)
    binding = {"registry_id": lamp.id, "entity_id": lamp.entity_id}
    bridge = DesktopBridge(hass, paired_entry, Socket())
    hass.config_entries.async_update_entry(paired_entry, options={VIEW: [lamp.id]})
    hass.services.async_register("light", "turn_on", lambda call: None)
    # An unshared group member must not add capabilities or leak its identity.
    hass.states.async_set("light.unshared_member", "on", {"supported_color_modes": ["rgbww"]})
    hass.states.async_set(lamp.entity_id, "off", {"entity_id": ["light.unshared_member"], "color_mode": None})
    reply = await request(bridge, "subscribe", bindings=[binding])
    row, = json.loads(json.dumps(reply))["rows"]
    assert row["available"] and row["state"] == "off" and row["actions"] == []
    attrs = row["attributes"]
    assert set(attrs["supported_color_modes"]) == {"hs", "xy", "color_temp"}
    assert (attrs["min_color_temp_kelvin"], attrs["max_color_temp_kelvin"]) == (2127, 6535)
    assert attrs["supported_features"] == 4 and attrs["effect_list"] == ["Calm"]
    assert "private-metadata" not in str(row) and "unshared_member" not in str(row)
    payload = {"binding": binding, "action": "light.turn_on", "data": {"rgb_color": [120, 11, 60]}}
    assert not (await request(bridge, "action", **payload))["ok"]
    hass.config_entries.async_update_entry(paired_entry, options={CONTROL: [lamp.id]})
    assert (await request(bridge, "action", **payload))["ok"]

    # A white-temperature bulb may publish an RGB reading derived from Kelvin.
    # Re-evaluate its declarations on every action, even if the registry still lists HS.
    hass.states.async_set(lamp.entity_id, "on", {"supported_color_modes": [ColorMode.COLOR_TEMP],
                          "supported_features": LightEntityFeature.TRANSITION, "color_mode": ColorMode.COLOR_TEMP,
                          "rgb_color": (255, 209, 163), "effect_list": []})
    live = bridge.catalog.row(binding)
    assert live["attributes"]["rgb_color"] == [255, 209, 163]
    assert live["attributes"]["supported_features"] == 32
    assert live["attributes"]["effect_list"] == []
    assert {f["name"] for f in live["actions"][0]["fields"]} == {"brightness_pct", "color_temp_kelvin"}
    assert not (await request(bridge, "action", **payload))["ok"]
    hass.states.async_remove(lamp.entity_id)
    offline = bridge.catalog.row(binding)
    assert not offline["available"] and "hs" in offline["attributes"]["supported_color_modes"]
    assert not (await request(bridge, "action", **payload))["ok"]
    await bridge.close()


@pytest.mark.parametrize(("mode", "extra", "fields"), [
    (ColorMode.WHITE, {}, {"brightness_pct"}),
    (ColorMode.ONOFF, {}, set()),
    (ColorMode.COLOR_TEMP, {}, {"brightness_pct", "color_temp_kelvin"}),
    (ColorMode.HS, {"hs_color": (280.5, 90)}, {"brightness_pct", "rgb_color"}),
    (ColorMode.XY, {"xy_color": (0.3, 0.4)}, {"brightness_pct", "rgb_color"}),
    (ColorMode.RGBW, {"rgbw_color": (20, 30, 40, 50)}, {"brightness_pct", "rgb_color"}),
    (ColorMode.RGBWW, {"rgbww_color": (20, 30, 40, 50, 60)}, {"brightness_pct", "rgb_color"}),
])
async def test_current_mode_on_light_without_registry_capabilities(flow_hass, paired_entry, mode, extra, fields):
    hass = flow_hass
    hass.services.async_register("light", "turn_on", lambda call: None)
    hass.states.async_set("light.desk", "on", {"color_mode": mode, **extra})
    hass.config_entries.async_update_entry(paired_entry, options={CONTROL: ["light.desk"]})
    bridge = DesktopBridge(hass, paired_entry, Socket())
    row, = (await request(bridge, "search", kind="light"))["rows"]
    assert row["attributes"]["supported_color_modes"] == [mode.value]
    for key, value in extra.items():
        assert row["attributes"][key] == list(value)
    assert {f["name"] for f in row["actions"][0]["fields"]} == fields
    if mode == ColorMode.COLOR_TEMP:
        kelvin = next(f for f in row["actions"][0]["fields"] if f["name"] == "color_temp_kelvin")
        assert (kelvin["min"], kelvin["max"]) == (2000, 6535)
    await bridge.close()


async def test_large_catalog_returns_sorted_pages_and_live_totals(flow_hass, paired_entry):
    bridge = DesktopBridge(flow_hass, paired_entry, Socket())
    ids = [f"sensor.office_{i:03d}" for i in range(400)]
    for entity_id in reversed(ids):
        flow_hass.states.async_set(entity_id, "19", {"friendly_name": "Office"})
    for offset in (0, 25, 100, 386, 400):
        page = await request(bridge, "search", kind="numeric", offset=offset)
        assert page["shared_total"] == page["total"] == len(ids)
        assert [row["entity_id"] for row in page["rows"]] == ids[offset:offset + 25]
    await bridge.close()


async def test_scoped_discovery_control_and_rename(flow_hass, paired_entry):
    hass = flow_hass
    reg = er.async_get(hass)
    lamp = reg.async_get_or_create("light", "test", "lamp", suggested_object_id="old_light")
    hass.states.async_set(lamp.entity_id, "on", {"friendly_name": "Office light", "supported_color_modes": ["rgb"],
                                                "access_token": "private_key", "entity_picture": "/api?token=keep_out"})
    hass.states.async_set("sensor.unshared", "7")
    calls = []

    @callback
    def tapped(call):
        calls.append(call.data)

    hass.services.async_register("light", "turn_on", tapped)
    hass.services.async_register("light", "turn_off", tapped)
    hass.config_entries.async_update_entry(paired_entry, options={VIEW_ALL: False})
    b = DesktopBridge(hass, paired_entry, Socket())
    await b.start()
    assert b.ws.frames == [{"type": "desktop_ready", "widget_templates": True, "camera_stream": True}]
    assert (await request(b, "search"))["total"] == 0
    hass.config_entries.async_update_entry(paired_entry, options={VIEW: stable_keys(hass, [lamp.entity_id])})
    row, = (await request(b, "search", query="office", limit=1))["rows"]
    assert row["registry_id"] == lamp.id and not row["actions"]
    assert "private_key" not in str(row) and "keep_out" not in str(row)
    binding = {"entity_id": lamp.entity_id, "registry_id": lamp.id}
    assert not (await request(b, "action", binding=binding, action="light.turn_on"))["ok"]
    hass.config_entries.async_update_entry(paired_entry, options={CONTROL: [lamp.id]})
    assert (await request(b, "search", kind="toggle"))["total"] == 1
    other = DesktopBridge(hass, SimpleNamespace(options={VIEW: []}), Socket())
    assert (await request(other, "search"))["total"] == 0
    assert not (await request(other, "action", binding=binding, action="light.turn_on"))["ok"]
    forged = {"entity_id": "sensor.unshared", "registry_id": uuid.uuid4().hex}
    assert not (await request(b, "action", binding=forged, action="light.turn_on"))["ok"]
    for data in ({"entity_id": "light.all"}, {"brightness_pct": 101}, {"rgb_color": [300, 0, 0]}):
        assert not (await request(b, "action", binding=binding, action="light.turn_on", data=data))["ok"]
    identifier = uuid.uuid4().hex
    msg = {"op": "action", "binding": binding, "action": "light.turn_on", "data": {"brightness_pct": 32}}
    await b._process(identifier, msg)
    assert b.ws.frames[-1]["ok"]
    await b._process(identifier, msg)
    assert not b.ws.frames[-1]["ok"]
    assert len(calls) == 1 and calls[0]["brightness_pct"] == 32 and calls[0]["entity_id"] == lamp.entity_id
    sub = await request(b, "subscribe", bindings=[binding])
    assert sub["ok"] and sub["rows"][0]["state"] == "on"
    hass.states.async_set(lamp.entity_id, "off")
    await asyncio.sleep(.15)
    await hass.async_block_till_done()
    assert b.ws.frames[-1]["id"] == sub["id"] and b.ws.frames[-1]["rows"][0]["state"] == "off"
    reg.async_update_entity(lamp.entity_id, new_entity_id="light.renamed")
    hass.states.async_set("light.renamed", "on")
    replacement = reg.async_get_or_create("light", "test", "new-light", suggested_object_id="old_light")
    assert replacement.id != lamp.id
    await asyncio.sleep(.15)
    await hass.async_block_till_done()
    assert b.ws.frames[-1]["rows"][0]["entity_id"] == "light.renamed"
    assert not (await request(b, "action", binding={"entity_id":replacement.entity_id}, action="light.turn_on"))["ok"]
    reg.async_remove("light.renamed")
    assert not (await request(b, "action", binding=binding, action="light.turn_on"))["ok"]
    await b.close()
    await other.close()
    assert b.unlisten is None and b.registry_unlisten is None and not b.tasks


async def test_search_across_device_area_and_entity_fields(flow_hass, paired_entry):
    hass = flow_hass
    await ar.async_load(hass)
    areas = ar.async_get(hass)
    area = areas.async_create("Living Room")
    attic = areas.async_create("Attic")
    private = areas.async_create("Study")
    devices = dr.async_get(hass)
    device = devices.async_get_or_create(config_entry_id=paired_entry.entry_id,
        identifiers={("example", "left")}, name="Ceiling fixture")
    devices.async_update_device(device.id, area_id=area.id, name_by_user="Pendant")
    registry = er.async_get(hass)
    lamp = registry.async_get_or_create("light", "example", "a", device_id=device.id,
                                        suggested_object_id="lamp_a")
    second = registry.async_get_or_create("light", "example", "b", device_id=device.id,
                                          suggested_object_id="lamp_b", original_name="Second lamp", has_entity_name=True)
    secret = registry.async_get_or_create("light", "example", "secret", device_id=device.id,
                                          suggested_object_id="unshared_spotlight", original_name="Spotlight",
                                          has_entity_name=True)
    registry.async_update_entity(secret.entity_id, area_id=private.id)
    for entity in (lamp, second, secret):
        hass.states.async_set(entity.entity_id, "on", {"friendly_name": "Reading lamp"})
    bridge = DesktopBridge(hass, paired_entry, Socket())
    hass.config_entries.async_update_entry(paired_entry, options={VIEW: []})
    empty = await request(bridge, "search")
    assert empty["areas"] == [] and empty["shared_total"] == empty["total"] == 0
    hass.config_entries.async_update_entry(paired_entry, options={VIEW: [lamp.id, second.id, lamp.entity_id]})
    for offset, entity in enumerate((lamp, second)):
        page = await request(bridge, "search", area=area.id, query="ROOM pendant, reading_light", limit=1, offset=offset)
        assert page["shared_total"] == page["total"] == 2
        assert page["areas"] == [{"id": area.id, "name": area.name}]
        row, = page["rows"]
        assert row["entity_id"] == entity.entity_id and row["device"] == "Pendant" and row["area"] == "Living Room"
    page = await request(bridge, "search", query="example lamp-b")
    assert [row["entity_id"] for row in page["rows"]] == [second.entity_id]
    for query, kind in ((secret.entity_id, "all"), ("absent", "all"), ("living lamp", "button")):
        page = await request(bridge, "search", query=query, kind=kind)
        assert page["rows"] == [] and page["total"] == 0 and page["shared_total"] == 2
    hass.states.async_set(second.entity_id, "on", {"friendly_name": "A copy of " + lamp.entity_id})
    page = await request(bridge, "search", query=lamp.entity_id)
    assert [row["entity_id"] for row in page["rows"]] == [lamp.entity_id, second.entity_id]
    registry.async_update_entity(second.entity_id, area_id=attic.id)
    areas.async_update(area.id, name="Lounge")
    page = await request(bridge, "search", area=area.id, query="pendant lounge", kind="light")
    assert page["areas"] == [{"id": attic.id, "name": attic.name}, {"id": area.id, "name": "Lounge"}]
    assert page["shared_total"] == 2 and page["total"] == 1 and page["rows"][0]["entity_id"] == lamp.entity_id
    hidden_area = await request(bridge, "search", area=private.id)
    assert hidden_area["rows"] == [] and hidden_area["areas"] == page["areas"]
    assert not (await request(bridge, "search", area=[area.id]))["ok"]
    hass.config_entries.async_update_entry(paired_entry, options={VIEW_ALL: False})
    empty = await request(bridge, "search", area=area.id)
    assert empty["shared_total"] == 0 and empty["areas"] == []
    await bridge.close()


async def test_search_pages_fit_with_large_area_menu(flow_hass, paired_entry):
    bridge = DesktopBridge(flow_hass, paired_entry, Socket())
    areas = [{"id": str(i), "name": "温" * 128} for i in range(128)]
    rows = [{"entity_id": f"select.input_{i}", "attributes": {"options": ["x" * 256] * 96}}
            for i in range(24)]

    async def search(query, kind, offset, limit, area_id, domain, menu_sources):
        return {"areas": areas.copy(), "domains": ["select"], "rows": rows[offset:offset + limit],
                "total": len(rows), "shared_total": len(rows)}

    with patch.object(bridge.catalog, "search", side_effect=search):
        first = await request(bridge, "search")
        assert first["areas"] == areas and 0 < len(first["rows"]) < len(rows)
        second = await request(bridge, "search", offset=len(first["rows"]))
        assert first["rows"] + second["rows"] == rows
        assert all(len(json.dumps(frame)) < 500_000 for frame in (first, second))
        # A large first row still fits on its own page if the optional area list shrinks.
        rows[0]["attributes"]["options"] = ["温" * 256] * 280
        large = await request(bridge, "search")
        assert large["rows"] == rows[:1] and 0 < len(large["areas"]) < len(areas)
        assert len(json.dumps(large)) < 500_000
    await bridge.close()


async def test_options_saved_action_and_revocation(flow_hass, paired_entry):
    hass = flow_hass
    calls = []

    @callback
    def press(call):
        calls.append(call.data)

    hass.services.async_register("sample", "mark", press)
    flows = hass.config_entries.options
    result = await flows.async_init(paired_entry.entry_id)
    assert "entities" in result["menu_options"]
    form = await flows.async_configure(result["flow_id"], {"next_step_id":"add_action"})
    assert form["step_id"] == "add_action"
    result = await flows.async_configure(form["flow_id"], {"name":"Mark", "sequence":[
        {"action":"sample.mark", "data":{"text":"private"}, "target":{"entity_id":["sensor.original"]}}]})
    assert result["type"] == "create_entry"
    key, = paired_entry.options[PRESETS]
    assert paired_entry.options["remote_enabled"]
    assert paired_entry.options[DESKTOP_ACCESS] == "control"
    b = DesktopBridge(hass, paired_entry, Socket())
    assert (await request(b, "search", kind="admin"))["rows"] == []
    result = await flows.async_init(paired_entry.entry_id)
    form = await flows.async_configure(result["flow_id"], {"next_step_id":"entities"})
    result = await flows.async_configure(form["flow_id"], {DESKTOP_ACCESS: "control", ADVANCED: True})
    assert result["type"] == "create_entry"
    row, = (await request(b, "search", kind="admin"))["rows"]
    assert row["entity_id"] == key and "private" not in str(row)
    binding = {"entity_id":key}
    assert not (await request(b, "action", binding=binding, action="run", data={"text":"changed"}))["ok"]
    assert (await request(b, "action", binding=binding, action="run"))["ok"]
    assert calls[0]["text"] == "private" and calls[0]["entity_id"] == ["sensor.original"]
    result = await flows.async_init(paired_entry.entry_id)
    form = await flows.async_configure(result["flow_id"], {"next_step_id":"remove_action"})
    await flows.async_configure(form["flow_id"], {"preset":key})
    assert not (await request(b, "action", binding=binding, action="run"))["ok"]
    await b.close()


async def test_detail_revocation_and_cancel(flow_hass, paired_entry):
    hass = flow_hass
    hass.states.async_set("camera.outside", "idle", {"access_token":"secret"})
    hass.config_entries.async_update_entry(paired_entry, options={VIEW:["camera.outside"]})
    bridge = DesktopBridge(hass, paired_entry, Socket())
    binding = {"entity_id":"camera.outside"}
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args):
        started.set()
        await release.wait()
        return {"image":"private-image"}

    with patch("custom_components.what.desktop_bridge.detail", side_effect=delayed):
        identifier = uuid.uuid4().hex
        msg = {"op":"detail", "id":identifier, "binding":binding, "kind":"camera"}
        await bridge.submit(msg)
        await asyncio.wait_for(started.wait(), 1)
        assert (await request(bridge, "cancel", target=identifier))["ok"]
        await hass.async_block_till_done()
        await asyncio.sleep(0)
        assert identifier not in bridge.cancelable
        started.clear()
        await bridge.submit({**msg, "id":uuid.uuid4().hex})
        await asyncio.wait_for(started.wait(), 1)
        hass.config_entries.async_update_entry(paired_entry, options={VIEW_ALL: False})
        release.set()
        await hass.async_block_till_done()
        assert bridge.ws.frames[-1]["ok"] is False
        assert "private-image" not in str(bridge.ws.frames)
    await bridge.close()


async def test_first_button_press_and_thermostat_range(flow_hass, paired_entry):
    hass = flow_hass
    calls = []

    @callback
    def record(call):
        calls.append((call.service, call.data))

    hass.services.async_register("input_button", "press", record)
    hass.services.async_register("climate", "set_temperature", record)
    hass.states.async_set("input_button.new", "unknown")
    hass.states.async_set("climate.office", "heat", {"supported_features": 3})
    hass.config_entries.async_update_entry(paired_entry, options={CONTROL: ["input_button.new", "climate.office"]})
    bridge = DesktopBridge(hass, paired_entry, Socket())
    button = {"entity_id": "input_button.new"}
    climate = {"entity_id": "climate.office"}
    assert (await request(bridge, "action", binding=button, action="input_button.press"))["ok"]
    hass.states.async_set("input_button.new", "unavailable")
    assert not (await request(bridge, "action", binding=button, action="input_button.press"))["ok"]
    row, = (await request(bridge, "search", kind="climate"))["rows"]
    assert {a["id"] for a in row["actions"]} == {"climate.set_temperature", "climate.set_temperature_range"}
    assert (await request(bridge, "action", binding=climate, action="climate.set_temperature",
                          data={"temperature": 22}))["ok"]
    assert not (await request(bridge, "action", binding=climate, action="climate.set_temperature_range",
                              data={"target_temp_low": 24, "target_temp_high": 19}))["ok"]
    assert (await request(bridge, "action", binding=climate, action="climate.set_temperature_range",
                          data={"target_temp_low": 19, "target_temp_high": 24}))["ok"]
    assert [service for service, _ in calls] == ["press", "set_temperature", "set_temperature"]
    assert calls[-1][1]["target_temp_high"] == 24
    await bridge.close()


async def test_group_details_check_current_members_and_individual_grants(flow_hass, paired_entry):
    hass = flow_hass
    binding = {"entity_id": "group.office"}
    group, lamp, hidden, offline, secret = "group.office", "light.desk", "sensor.hidden", "sensor.offline", "input_text.secret"
    members = [lamp, hidden, offline, secret, "sensor.missing", lamp, group]
    hass.states.async_set(group, "on", {"entity_id": members})
    hass.states.async_set(lamp, "on", {"friendly_name": "Desk lamp", "access_token": "private token"})
    hass.states.async_set(hidden, "private state")
    hass.states.async_set(offline, "unavailable")
    hass.states.async_set(secret, "password", {"mode": "password"})
    hass.config_entries.async_update_entry(paired_entry, options={CONTROL: [group], VIEW: [lamp, offline, secret]})
    bridge = DesktopBridge(hass, paired_entry, Socket())
    params = {"binding": binding, "kind": "group"}
    result = await request(bridge, "detail", **params)
    assert result["data"] == {"items": [{"entity_id": lamp, "name": "Desk lamp", "state": "on", "unit": ""}]}
    assert (await request(bridge, "subscribe", bindings=[binding]))["rows"][0]["actions"] == []
    assert not (await request(bridge, "action", binding={"entity_id": lamp}, action="light.turn_off"))["ok"]
    assert not (await request(bridge, "detail", binding={"entity_id": lamp}, kind="group"))["ok"]

    async def queued_detail(change):
        async with bridge.send_lock:
            task = asyncio.create_task(request(bridge, "detail", **params))
            await asyncio.sleep(0)
            assert not task.done()
            change()
        return await task

    # A membership edit can happen independently of this pairing's grant revision.
    result = await queued_detail(lambda: hass.states.async_set(group, "on", {"entity_id": [hidden]}))
    assert result["data"] == {"items": []}
    hass.states.async_set(group, "on", {"entity_id": members})
    result = await queued_detail(lambda: hass.config_entries.async_update_entry(paired_entry, options={VIEW: [group]}))
    assert not result["ok"] and "data" not in result
    assert (await request(bridge, "detail", **params))["data"] == {"items": []}
    await bridge.close()


async def test_automatic_widget_separates_live_capabilities_from_per_pc_actions(flow_hass, paired_entry):
    hass = flow_hass
    registry = er.async_get(hass)
    attrs = {"hvac_modes": ["off", "auto", "cool", "dry", "heat", "fan_only"],
             "fan_modes": ["auto", "quiet", "low", "medium", "high"], "preset_modes": ["none", "away"],
             "swing_modes": ["up_down_auto", "highest", "middle", "normal", "lowest", "3d_auto"],
             "min_temp": 10, "max_temp": 31, "target_temp_step": 0.5}
    climate = registry.async_get_or_create("climate", "example", "air-con", suggested_object_id="air_con",
                                           capabilities=attrs, supported_features=953)
    binding = {"entity_id": climate.entity_id, "registry_id": climate.id}
    hass.states.async_set(climate.entity_id, "cool", {"current_temperature": 24.5, "temperature": 21})
    calls = []

    @callback
    def record(call):
        calls.append((call.service, dict(call.data)))

    for service in ("set_hvac_mode", "set_fan_mode", "set_preset_mode", "set_swing_mode", "set_temperature",
                    "set_temperature_range", "turn_off", "turn_on"):
        hass.services.async_register("climate", service, record)
    viewer = DesktopBridge(hass, SimpleNamespace(options={VIEW: [climate.id]}), Socket())
    controller = DesktopBridge(hass, paired_entry, Socket())
    searched, = (await request(viewer, "search"))["rows"]
    assert searched["actions"] == [] and "capabilities" not in searched
    read, = (await request(viewer, "subscribe", bindings=[binding]))["rows"]
    writable, = (await request(controller, "subscribe", bindings=[binding]))["rows"]
    assert read["actions"] == [] and read["capabilities"] == writable["actions"]
    assert "capabilities" not in writable
    assert read["attributes"]["current_temperature"] == 24.5
    assert read["attributes"]["temperature_unit"] == hass.config.units.temperature_unit
    fields = {action["id"]: action["fields"] for action in read["capabilities"]}
    assert fields["climate.set_hvac_mode"][0]["options"] == attrs["hvac_modes"]
    assert fields["climate.set_fan_mode"][0]["options"] == attrs["fan_modes"]
    assert fields["climate.set_swing_mode"][0]["options"] == attrs["swing_modes"]
    assert fields["climate.set_preset_mode"][0]["options"] == attrs["preset_modes"]
    assert "climate.set_temperature_range" not in fields
    temperature, = fields["climate.set_temperature"]
    assert (temperature["min"], temperature["max"], temperature["step"]) == (10, 31, 0.5)
    options = {"binding": binding, "action": "climate.set_temperature", "data": {"temperature": 21.5}}
    assert not (await request(viewer, "action", **options))["ok"]
    assert (await request(controller, "action", **options))["ok"]
    assert calls == [("set_temperature", {"entity_id": climate.entity_id, "temperature": 21.5})]
    # A live feature removal takes precedence over the registry. Prior grants and
    # the list previously rendered by the client cannot authorize a stale field.
    hass.states.async_set(climate.entity_id, "cool", {"supported_features": 0, "hvac_modes": ["off", "cool"]})
    changed = controller.catalog.row(binding, include_capabilities=True)
    assert {s["id"] for s in changed["actions"]} == {"climate.set_hvac_mode"}
    assert not (await request(controller, "action", **options))["ok"]
    hass.config_entries.async_update_entry(paired_entry, options={VIEW: [climate.id]})
    assert not (await request(controller, "action", binding=binding, action="climate.set_hvac_mode",
                              data={"hvac_mode": "off"}))["ok"]
    assert len(calls) == 1
    await viewer.close()
    await controller.close()


@pytest.mark.parametrize(("domain", "features", "attributes", "service", "data"), [
    ("cover", 128, {"current_tilt_position": 20}, "set_cover_tilt_position", {"tilt_position": 70}),
    ("fan", 2, {"oscillating": False}, "oscillate", {"oscillating": True}),
    ("humidifier", 1, {"available_modes": ["auto", "normal"]}, "set_mode", {"mode": "auto"}),
    ("water_heater", 2, {"operation_list": ["heat_pump", "off"]}, "set_operation_mode", {"operation_mode": "heat_pump"}),
    ("media_player", 2, {"media_duration": 90, "media_position": 24}, "media_seek", {"seek_position": 60}),
    ("vacuum", 32, {"fan_speed_list": ["quiet", "power"]}, "set_fan_speed", {"fan_speed": "quiet"}),
    ("valve", 4, {"current_position": 20}, "set_valve_position", {"position": 75}),
    ("lawn_mower", 4, {}, "dock", {}),
    ("lawn_mower", 9, {}, "stop", {}),
    ("select", 0, {"options": ["Day", "Night"]}, "select_option", {"option": "Night"}),
    ("lock", 1, {"code_format": r"^\d+$"}, "open", {"code": "1928"}),
    ("alarm_control_panel", 16, {}, "alarm_arm_custom_bypass", {}),
    ("camera", 1, {}, "turn_off", {}),
    ("image_processing", 0, {}, "scan", {}),
    ("siren", 31, {"available_tones": {1: "Chime", 2: "Alarm"}}, "turn_on",
     {"tone": "Chime", "volume_level": 0.25, "duration": 10}),
    ("calendar", 1, {}, "create_event", {"summary": "Shopping", "start_date_time": "2026-11-20T15:00:00",
                                         "end_date_time": "2026-11-20T16:00:00"}),
    ("todo", 4, {}, "update_item", {"item": "test-uid", "status": "completed"}),
    ("notify", 1, {}, "send_message", {"message": "Hello", "title": "Desk"}),
    ("assist_satellite", 1, {}, "announce", {"message": "Hello"}),
    ("remote", 4, {"activity_list": ["TV", "Game"]}, "turn_on", {"activity": "TV"}),
])
async def test_automatic_domain_action_is_scoped_and_feature_gated(flow_hass, paired_entry, domain, features,
                                                                    attributes, service, data):
    hass = flow_hass
    entity = domain + ".desk"
    initial = "unknown" if domain in ("notify", "image_processing", "select") else "on"
    hass.states.async_set(entity, initial, {"supported_features": features, **attributes})
    calls = []

    @callback
    def record(call):
        calls.append(dict(call.data))

    hass.services.async_register(domain, service, record)
    bridge = DesktopBridge(hass, paired_entry, Socket())
    binding = {"entity_id": entity}
    key = "remote.select_activity" if domain == "remote" else domain + "." + service
    hass.config_entries.async_update_entry(paired_entry, options={DESKTOP_ACCESS: "view"})
    read, = (await request(bridge, "subscribe", bindings=[binding]))["rows"]
    assert not read["actions"]
    assert key in {a["id"] for a in read["capabilities"]}
    assert not (await request(bridge, "action", binding=binding, action=key, data=data))["ok"]
    hass.config_entries.async_update_entry(paired_entry, options={DESKTOP_ACCESS: "control"})
    assert not (await request(bridge, "action", binding=binding, action=key,
                              data={**data, "entity_id": domain + ".unshared"}))["ok"]
    assert (await request(bridge, "action", binding=binding, action=key, data=data))["ok"]
    assert calls == [{"entity_id": entity, **data}]
    await bridge.close()


async def test_unrecognised_entity_and_password_helper_have_safe_fallbacks(flow_hass, paired_entry):
    hass = flow_hass
    entity = "unrecognised.example"
    hass.states.async_set(entity, "42", {"unit_of_measurement": "rpm", "access_token": "DO-NOT-SHARE"})
    hass.states.async_set("input_text.secret", "DO-NOT-SHARE", {"mode": "password", "max": 64})
    for domain in ("unrecognised", "input_text"):
        hass.services.async_register(domain, "set_value", lambda _: None)
    hass.config_entries.async_update_entry(paired_entry, options={CONTROL: [entity, "input_text.secret"]})
    bridge = DesktopBridge(hass, paired_entry, Socket())
    rows = (await request(bridge, "subscribe", bindings=[{"entity_id": entity}, {"entity_id": "input_text.secret"}]))["rows"]
    assert rows[0]["state"] == "42" and rows[0]["unit"] == "rpm"
    assert not rows[1]["available"] and not rows[1]["attributes"]
    assert all(not row["actions"] and not row.get("capabilities") for row in rows)
    assert "DO-NOT-SHARE" not in json.dumps(rows)
    await bridge.close()


async def test_every_home_assistant_entity_platform_can_be_browsed_and_watched(flow_hass, paired_entry):
    from homeassistant.const import Platform

    hass = flow_hass
    domains = {p.value for p in Platform} | {"automation", "person", "zone", "group", "custom_widget"}
    entities = {f"{domain}.desktop_fixture" for domain in domains}
    for entity_id in entities:
        hass.states.async_set(entity_id, "test state", {"friendly_name": "Desktop fixture"})
    bridge = DesktopBridge(hass, paired_entry, Socket())
    discovered = set()
    while len(discovered) < len(entities):
        result = await request(bridge, "search", query="Desktop fixture", limit=25, offset=len(discovered))
        page = {row["entity_id"] for row in result["rows"]}
        assert page and not page & discovered
        discovered.update(page)
    assert discovered == entities
    result = await request(bridge, "subscribe", bindings=[{"entity_id": item} for item in sorted(entities)])
    assert {row["domain"] for row in result["rows"]} == domains
    assert all(row["state"] == "test state" and not row["actions"] for row in result["rows"])
    await bridge.close()


async def test_scoped_calendar_weather_and_snapshot_details(flow_hass, paired_entry):
    from homeassistant.core import SupportsResponse
    from homeassistant.components.camera import Image
    from PIL import Image as PillowImage

    hass = flow_hass
    ids = ["camera.outside", "weather.home", "calendar.home"]
    for entity_id in ids:
        hass.states.async_set(entity_id, "idle", {"supported_features": 1})
    hass.config_entries.async_update_entry(paired_entry, options={VIEW: ids})

    @callback
    def forecast(call):
        assert call.data["entity_id"] == "weather.home" and call.data["type"] == "daily"
        return {"weather.home": {"forecast": [{"temperature": 12, "condition": "sunny", "private": "hidden"}]}}

    @callback
    def calendar(call):
        assert call.data["entity_id"] == "calendar.home"
        return {"calendar.home": {"events": [{"summary":"Lunch", "description":"hidden", "start":"12:00"}]}}

    hass.services.async_register("weather", "get_forecasts", forecast, supports_response=SupportsResponse.ONLY)
    hass.services.async_register("calendar", "get_events", calendar, supports_response=SupportsResponse.ONLY)
    bridge = DesktopBridge(hass, paired_entry, Socket())
    snapshot = BytesIO()
    PillowImage.new("RGB", (1, 1), "blue").save(snapshot, "JPEG")
    image = Image(content=snapshot.getvalue(), content_type="image/jpeg")
    with patch("homeassistant.components.camera.async_get_image", return_value=image) as capture:
        reply = await request(bridge, "detail", binding={"entity_id": ids[0]}, kind="camera")
        assert reply["data"]["image"].startswith("data:image/jpeg;base64,")
        with PillowImage.open(BytesIO(base64.b64decode(reply["data"]["image"].split(",", 1)[1]))) as decoded:
            assert decoded.size == (1, 1) and decoded.getpixel((0, 0))[2] > 240
        capture.assert_awaited_once_with(hass, ids[0], width=320, height=180)
    oversized = BytesIO()
    PillowImage.new("1", (4001, 4000)).save(oversized, format="PNG")
    with patch("homeassistant.components.camera.async_get_image",
               return_value=SimpleNamespace(content_type="image/png", content=oversized.getvalue())):
        reply = await request(bridge, "detail", binding={"entity_id": ids[0]}, kind="camera")
        assert not reply["ok"] and reply["message"] == "The image exceeds the preview resolution limit."
    reply = await request(bridge, "detail", binding={"entity_id": ids[1]}, kind="weather")
    assert reply["data"]["forecast"] == [{"temperature": 12, "condition": "sunny"}]
    reply = await request(bridge, "detail", binding={"entity_id": ids[2]}, kind="calendar")
    assert reply["data"]["events"] == [{"summary":"Lunch", "start":"12:00"}]
    await bridge.close()


async def test_camera_recovers_from_cached_snapshots_without_crossing_grants(flow_hass, paired_entry):
    from homeassistant.components.camera import CameraEntityFeature, Image
    from homeassistant.exceptions import HomeAssistantError
    from PIL import Image as PillowImage

    def jpeg(colour, side=4):
        buffer = BytesIO()
        PillowImage.new("RGB", (side, side), colour).save(buffer, "JPEG")
        return buffer.getvalue()

    hass = flow_hass
    entity_id = "camera.printer"
    attrs = {"snapshot_supported": True, "go2rtc_stream_name": "private-stream",
             "stream_source": "rtsp://private-source"}
    hass.states.async_set(entity_id, "idle", attrs)
    hass.states.async_set("camera.other", "idle", attrs)
    hass.config_entries.async_update_entry(paired_entry, options={VIEW_ALL: False, VIEW: [entity_id]})
    bridge = DesktopBridge(hass, paired_entry, Socket())
    options = {"binding": {"entity_id": entity_id}, "kind": "camera"}
    stream = SimpleNamespace(async_get_image=AsyncMock(side_effect=[jpeg("blue"), jpeg("green"), TimeoutError]))
    camera = SimpleNamespace(stream=None, supported_features=CameraEntityFeature.STREAM)

    async def create():
        camera.stream = stream
        return stream

    camera.async_create_stream = AsyncMock(side_effect=create)
    try:
        with (patch("homeassistant.components.camera.get_camera_from_entity_id", return_value=camera) as lookup,
              patch("homeassistant.components.camera.async_get_image", return_value=Image("image/jpeg", jpeg("red"))) as capture):
            denied = await request(bridge, "detail", binding={"entity_id": "camera.other"}, kind="camera", prefer_stream=True)
            assert not denied["ok"]
            first = await request(bridge, "detail", **options)
            assert first["ok"] and not first["data"].get("stream_frame")
            lookup.assert_not_called()
            one = await request(bridge, "detail", **options, prefer_stream=True)
            two = await request(bridge, "detail", **options, prefer_stream=True)
            assert one["data"]["stream_frame"] and two["data"]["stream_frame"]
            assert len({result["data"]["image"] for result in (first, one, two)}) == 3
            lookup.assert_called_with(hass, entity_id)
            camera.async_create_stream.assert_awaited_once()
            stream.async_get_image.assert_awaited_with(width=320, height=180, wait_for_next_keyframe=True)
            assert "private-" not in str(bridge.ws.frames)
            fallback = await request(bridge, "detail", **options, prefer_stream=True)
            assert fallback["data"] == first["data"]
            capture.return_value = Image("image/jpeg", jpeg("white", 1))
            placeholder = await request(bridge, "detail", **options)
            assert placeholder["code"] == "snapshot_unavailable" and "data" not in placeholder
            for err in (HomeAssistantError("Unable to get image"),
                        HomeAssistantError(translation_domain="camera", translation_key="image_unavailable")):
                capture.side_effect = err
                missing = await request(bridge, "detail", **options)
                assert missing["code"] == "snapshot_unavailable"
            hass.states.async_set(entity_id, "idle", {"snapshot_supported": False})
            capture.reset_mock()
            unsupported = await request(bridge, "detail", **options, prefer_stream=True)
            assert not unsupported["ok"] and "live video" in unsupported["message"]
            capture.assert_not_awaited()
            hass.states.async_set(entity_id, "idle", {})
            capture.side_effect = None
            capture.return_value = Image("image/jpg; charset=binary", jpeg("red"))
            ordinary = await request(bridge, "detail", **options, prefer_stream=True)
            assert ordinary["data"] == first["data"]
            assert lookup.call_count == 3

            async def revoke(**_kwargs):
                hass.config_entries.async_update_entry(paired_entry, options={VIEW_ALL: False})
                return jpeg("yellow")

            hass.states.async_set(entity_id, "idle", attrs)
            stream.async_get_image.side_effect = revoke
            revoked = await request(bridge, "detail", **options, prefer_stream=True)
            assert not revoked["ok"] and "data" not in revoked
    finally:
        await bridge.close()


async def test_scoped_image_and_todo_details(flow_hass, paired_entry):
    from homeassistant.components.image import Image
    from homeassistant.core import SupportsResponse
    from PIL import Image as PillowImage, PngImagePlugin

    hass = flow_hass
    photo, tasks = "image.front", "todo.chores"
    for entity_id in (photo, tasks, "image.other", "todo.other"):
        hass.states.async_set(entity_id, "1", {"entity_picture": "https://private.test/token"})
    hass.config_entries.async_update_entry(paired_entry, options={VIEW_ALL: False, VIEW: [photo, tasks]})
    bridge = DesktopBridge(hass, paired_entry, Socket())

    metadata = PngImagePlugin.PngInfo()
    metadata.add_text("Comment", "private source metadata")
    picture = BytesIO()
    PillowImage.new("RGBA", (1600, 900), (17, 54, 116, 128)).save(picture, "PNG", pnginfo=metadata)
    source = Image(content_type="image/png", content=picture.getvalue())
    with patch("homeassistant.components.image.async_get_image", return_value=source) as fetch:
        for entity_id in ("image.other", tasks):
            assert not (await request(bridge, "detail", binding={"entity_id": entity_id}, kind="image"))["ok"]
        fetch.assert_not_awaited()
        result = await request(bridge, "detail", binding={"entity_id": photo}, kind="image")
        fetch.assert_awaited_once_with(hass, photo)
        media_type, encoded = result["data"]["image"].split(",", 1)
        assert media_type == "data:image/png;base64"
        preview = base64.b64decode(encoded)
        assert len(preview) < 240_000 and b"private" not in preview
        with PillowImage.open(BytesIO(preview)) as decoded:
            assert decoded.size == (320, 180) and decoded.getpixel((0, 0))[3] == 128
        fetch.return_value = Image(content_type="image/png", content=b"<svg/>")
        assert not (await request(bridge, "detail", binding={"entity_id": photo}, kind="image"))["ok"]

    @callback
    def get_items(call):
        assert call.data["entity_id"] == tasks
        assert set(call.data["status"]) == {"needs_action", "completed"}
        entries = [{"uid": f"uid-{index}", "summary": "Shared item", "status": "completed" if index else "needs_action",
                    "description": "private description", "due": "private date"} for index in range(60)]
        return {tasks: {"items": entries}, "todo.other": {"items": [{"summary": "another home"}]}}

    hass.services.async_register("todo", "get_items", get_items, supports_response=SupportsResponse.ONLY)
    result = await request(bridge, "detail", binding={"entity_id": tasks}, kind="todo")
    items = result["data"]["items"]
    assert len(items) == 50 and result["data"]["has_more"]
    assert items[0] == {"uid": "uid-0", "summary": "Shared item", "status": "needs_action"}
    assert items[-1] == {"uid": "uid-49", "summary": "Shared item", "status": "completed"}
    assert "private" not in str(result) and "another home" not in str(result)
    assert not (await request(bridge, "detail", binding={"entity_id": "todo.other"}, kind="todo"))["ok"]
    assert not (await request(bridge, "action", binding={"entity_id": tasks}, action="todo.update_item",
                              data={"item": "uid-0", "status": "completed"}))["ok"]
    await bridge.close()


@pytest.mark.parametrize("remote", [False, True])
async def test_open_page_uses_the_selected_installation_origin(flow_hass, paired_entry, remote):
    flow_hass.config_entries.async_update_entry(paired_entry, options={VIEW: ["sensor.desk"]})
    bridge = DesktopBridge(flow_hass, paired_entry, Socket(), remote=remote)
    with patch("custom_components.what.desktop_bridge.get_url", return_value="https://house.test:8123/path?private=yes") as get:
        await bridge.start()
    get.assert_called_once_with(flow_hass, prefer_external=remote)
    expected = {"type": "desktop_ready", "widget_templates": True, "web_url": "https://house.test:8123"}
    if not remote:
        expected["camera_stream"] = True
    assert bridge.ws.frames == [expected]
    await bridge.close()


async def test_saved_native_device_action(flow_hass, paired_entry):
    hass = flow_hass
    device = dr.async_get(hass).async_get_or_create(config_entry_id=paired_entry.entry_id,
        identifiers={("example", "test-switch")}, name="Office switch")
    outlet = er.async_get(hass).async_get_or_create("switch", "example", "outlet", device_id=device.id)
    calls = []

    @callback
    def on(call):
        calls.append(call.data)

    hass.services.async_register("switch", "turn_on", on)
    sequence = [{"type": "turn_on", "device_id": device.id, "entity_id": outlet.id, "domain": "switch"}]
    flow = hass.config_entries.options
    menu = await flow.async_init(paired_entry.entry_id)
    form = await flow.async_configure(menu["flow_id"], {"next_step_id": "add_action"})
    result = await flow.async_configure(form["flow_id"], {"name": "Office power", "sequence": sequence})
    assert result["type"] == "create_entry"
    key, = paired_entry.options[PRESETS]
    hass.config_entries.async_update_entry(paired_entry, options={**paired_entry.options, ADVANCED: True})
    bridge = DesktopBridge(hass, paired_entry, Socket())
    result = await request(bridge, "action", binding={"entity_id": key}, action="run")
    assert result["ok"] and len(calls) == 1
    assert outlet.entity_id in calls[0]["entity_id"]
    hass.config_entries.async_update_entry(paired_entry, options={**paired_entry.options, DESKTOP_ACCESS: "view"})
    assert not (await request(bridge, "search", kind="admin"))["rows"]
    assert not (await request(bridge, "action", binding={"entity_id": key}, action="run"))["ok"]
    assert len(calls) == 1
    await bridge.close()


async def test_read_and_control_picker_compatibility(flow_hass, paired_entry):
    hass = flow_hass
    hass.services.async_register("light", "turn_on", lambda call: None)
    hass.states.async_set("light.read", "on")
    hass.states.async_set("light.control", "off")
    hass.states.async_set("sensor.energy", "unavailable", {"state_class": "total_increasing"})
    hass.states.async_set("sensor.message", "unknown")
    hass.config_entries.async_update_entry(paired_entry, options={
        VIEW: ["light.read", "sensor.energy", "sensor.message"], CONTROL: ["light.control"],
    })
    bridge = DesktopBridge(hass, paired_entry, Socket())
    for kind, expected in (("light", ["light.control", "light.read"]),
                           ("control:light", ["light.control"]), ("numeric", ["sensor.energy"])):
        assert [r["entity_id"] for r in (await request(bridge, "search", kind=kind))["rows"]] == expected
    await bridge.close()


async def test_watched_script_refreshes_after_reregistration_without_state_change(flow_hass, paired_entry, tmp_path):
    hass = flow_hass
    calls = []

    @callback
    def record(call):
        calls.append(call.data)

    hass.states.async_set("script.timer", "off")
    hass.services.async_register("script", "timer", record)
    hass.services.async_register("script", "turn_on", record)
    hass.config_entries.async_update_entry(paired_entry, options={CONTROL: ["script.timer"]})
    await hass.async_block_till_done()
    bridge = DesktopBridge(hass, paired_entry, Socket())
    binding = {"entity_id": "script.timer"}
    other = await second_home(tmp_path)
    second = DesktopBridge(other, SimpleNamespace(options={CONTROL: ["script.timer"]}), Socket())

    def fields(name):
        return {"script": {"timer": {"fields": {name: {"required": True, "selector": {"text": {}}}}}}}

    def field_name(frame):
        return frame["rows"][0]["actions"][0]["fields"][0]["name"]

    try:
        other.states.async_set("script.timer", "off")
        other.services.async_register("script", "timer", record)
        other.services.async_register("script", "turn_on", record)
        await other.async_block_till_done()
        schemas = {hass: fields("morning"), other: fields("afternoon")}
        with patch("custom_components.what.desktop_bridge.async_get_all_descriptions",
                   side_effect=schemas.get) as descriptions:
            initial = await request(bridge, "subscribe", bindings=[binding])
            assert field_name(initial) == "morning"
            assert field_name(await request(second, "subscribe", bindings=[binding])) == "afternoon"
            schemas[hass] = fields("evening")
            hass.services.async_remove("script", "timer")
            hass.services.async_register("script", "timer", record)
            async with asyncio.timeout(3):
                while field_name(bridge.ws.frames[-1]) != "evening":
                    await asyncio.sleep(.01)
            assert bridge.ws.frames[-1]["id"] == initial["id"]
            assert descriptions.await_count == 3
            assert not (await request(bridge, "action", action="script.timer", binding=binding,
                                      data={"morning": "one"}))["ok"]
            assert not calls
            assert (await request(bridge, "action", action="script.timer", binding=binding,
                                  data={"evening": "two"}))["ok"]
            assert calls == [{"entity_id": "script.timer", "variables": {"evening": "two"}}]
            # Removing the last field must invalidate a draft without a state
            # change, even if another home has an entity with the same ID.
            schemas[hass] = {"script": {"timer": {"fields": {}}}}
            hass.services.async_remove("script", "timer")
            hass.services.async_register("script", "timer", record)
            async with asyncio.timeout(3):
                while bridge.ws.frames[-1]["type"] != "desktop_states":
                    await asyncio.sleep(.01)
            assert bridge.ws.frames[-1]["rows"][0]["actions"][0]["fields"] == []
            assert not (await request(bridge, "action", action="script.timer", binding=binding,
                                      data={"evening": "draft"}))["ok"]
            assert len(calls) == 1
            assert len(second.ws.frames) == 1 and field_name(second.ws.frames[0]) == "afternoon"
            assert (await request(second, "action", action="script.timer", binding=binding,
                                  data={"afternoon": "three"}))["ok"]
            assert calls[-1] == {"entity_id": "script.timer", "variables": {"afternoon": "three"}}
    finally:
        await second.close()
        await other.async_stop()
        await bridge.close()


async def test_script_field_validation_and_uncertain_action(flow_hass, paired_entry):
    hass = flow_hass
    calls = []

    @callback
    def record(call):
        calls.append(call.data)

    hass.states.async_set("script.arrival", "off")
    hass.services.async_register("script", "arrival", record)
    hass.services.async_register("script", "turn_on", record)
    hass.config_entries.async_update_entry(paired_entry, options={CONTROL: ["script.arrival"]})
    bridge = DesktopBridge(hass, paired_entry, Socket())
    description = {"script": {"arrival": {"fields": {
        "brightness": {"required": True, "selector": {"number": {"min": 0, "max": 100}}},
        "pin": {"selector": {"text": {"type": "password"}}},
    }}}}
    binding = {"entity_id": "script.arrival"}
    with patch("custom_components.what.desktop_bridge.async_get_all_descriptions", return_value=description):
        row, = (await request(bridge, "search", kind="script"))["rows"]
        fields = {field["name"]: field for field in row["actions"][0]["fields"]}
        assert fields["pin"]["sensitive"] and fields["brightness"]["required"]
        assert not (await request(bridge, "action", binding=binding, action="script.arrival", data={}))["ok"]
        assert (await request(bridge, "action", binding=binding, action="script.arrival",
                              data={"brightness": 50}))["ok"]
        assert calls == [{"entity_id": "script.arrival", "variables": {"brightness": 50}}]
        with patch.object(type(hass.services), "async_call", side_effect=TimeoutError):
            result = await request(bridge, "action", binding=binding, action="script.arrival",
                                   data={"brightness": 75})
            assert not result["ok"] and "Check the target" in result["message"]
    await bridge.close()


@pytest.mark.parametrize("operation", ["subscribe", "search"])
async def test_password_change_while_desktop_frame_waits(flow_hass, paired_entry, operation):
    hass = flow_hass
    secret, other = "input_text.pending", "sensor.neighbour"
    hass.states.async_set(secret, "old private text", {"mode": "text"})
    hass.states.async_set(other, "42")
    hass.config_entries.async_update_entry(paired_entry, options={VIEW: [secret, other]})
    bridge = DesktopBridge(hass, paired_entry, Socket())
    options = {"bindings": [{"entity_id": secret}, {"entity_id": other}]} if operation == "subscribe" else {}
    try:
        initial = await request(bridge, operation, **options)
        assert "old private text" in json.dumps(initial)
        async with bridge.send_lock:
            task = asyncio.create_task(request(bridge, operation, **options))
            await asyncio.sleep(0)
            assert not task.done()
            hass.states.async_set(secret, "new private text", {"mode": "password"})
        result = await task
        assert "private text" not in json.dumps(result)
        assert any(row["entity_id"] == other and row["state"] == "42" for row in result["rows"])
        assert all(not row["available"] and not row["actions"] for row in result["rows"] if row["entity_id"] == secret)
    finally:
        await bridge.close()


@pytest.mark.parametrize("kind,new_state", [("camera", "unavailable"), ("image", "unavailable"), ("image", "new")])
async def test_obsolete_picture_waiting_for_the_socket(flow_hass, paired_entry, kind, new_state):
    hass = flow_hass
    entity = kind + ".example"
    hass.states.async_set(entity, "old")
    hass.config_entries.async_update_entry(paired_entry, options={VIEW: [entity]})
    bridge = DesktopBridge(hass, paired_entry, Socket())
    fetched = asyncio.Event()

    async def picture(*args):
        fetched.set()
        return {"image": "obsolete-pixels"}

    try:
        with patch("custom_components.what.desktop_bridge.detail", side_effect=picture):
            async with bridge.send_lock:
                task = asyncio.create_task(request(bridge, "detail", kind=kind, binding={"entity_id": entity}))
                await asyncio.wait_for(fetched.wait(), 1)
                assert not task.done()
                hass.states.async_set(entity, new_state)
            result = await task
            assert not result["ok"] and "obsolete-pixels" not in json.dumps(bridge.ws.frames)
            hass.states.async_set(entity, "ready")
            assert (await request(bridge, "detail", kind=kind, binding={"entity_id": entity}))["ok"]
    finally:
        await bridge.close()


@pytest.mark.parametrize("during_validation", [False, True])
async def test_desktop_action_cannot_cross_a_regrant(flow_hass, paired_entry, during_validation):
    hass = flow_hass
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=paired_entry.entry_id, identifiers={("example", "test_device")})
    preset = {"name": "Example", "device_action": {"domain": "example", "device_id": device.id}}
    options = {DESKTOP_ACCESS: "control", ADVANCED: True, PRESETS: {"what_action.test": preset}}
    hass.config_entries.async_update_entry(paired_entry, options=options)
    bridge = DesktopBridge(hass, paired_entry, Socket())
    started, release = asyncio.Event(), asyncio.Event()

    async def validate(hass, config):
        started.set()
        await release.wait()
        return config

    try:
        with (patch("custom_components.what.desktop_bridge.device_action.async_validate_action_config",
                    side_effect=validate),
              patch("custom_components.what.desktop_bridge.device_action.async_call_action_from_config",
                    new_callable=AsyncMock) as run):
            msg = {"op": "action", "id": uuid.uuid4().hex, "binding": {"entity_id": "what_action.test"}, "action": "run"}
            await bridge.submit(msg)
            if during_validation:
                await asyncio.wait_for(started.wait(), 1)
            hass.config_entries.async_update_entry(paired_entry, options={DESKTOP_ACCESS: "view"})
            hass.config_entries.async_update_entry(paired_entry, options=dict(options))
            release.set()
            await hass.async_block_till_done()
            run.assert_not_awaited()
            assert bridge.ws.frames[-1]["ok"] is False
            await bridge.submit({**msg, "id": uuid.uuid4().hex})
            await hass.async_block_till_done()
            run.assert_awaited_once()
            assert bridge.ws.frames[-1]["ok"] is True
    finally:
        release.set()
        await bridge.close()


@pytest.mark.parametrize("operation", ["subscribe", "search"])
async def test_disabled_registry_row_while_desktop_frame_waits(flow_hass, paired_entry, operation):
    hass = flow_hass
    registry = er.async_get(hass)
    item = registry.async_get_or_create("sensor", "example", "sensitive")
    other = "sensor.still_allowed"
    hass.states.async_set(item.entity_id, "private-reading", {"friendly_name": "private-label"})
    hass.states.async_set(other, "42")
    hass.config_entries.async_update_entry(paired_entry, options={VIEW: [item.id, other]})
    bridge = DesktopBridge(hass, paired_entry, Socket())
    options = {"bindings": [{"registry_id": item.id}, {"entity_id": other}]} if operation == "subscribe" else {}
    ready = asyncio.Event()
    send = bridge._send

    async def wait_at_send(message, **kwargs):
        if message.get("type") == "desktop_result":
            assert "private-reading" in json.dumps(message)
            ready.set()
        await send(message, **kwargs)

    try:
        with patch.object(bridge, "_send", side_effect=wait_at_send):
            async with bridge.send_lock:
                pending = asyncio.create_task(request(bridge, operation, **options))
                await asyncio.wait_for(ready.wait(), 1)
                registry.async_update_entity(item.entity_id, disabled_by=er.RegistryEntryDisabler.USER)
            result = await pending
        assert "private-" not in json.dumps(result)
        assert any(row["entity_id"] == other and row["state"] == "42" for row in result["rows"])
        if operation == "subscribe":
            hidden, = [row for row in result["rows"] if row.get("registry_id") == item.id]
            assert not hidden["available"] and not hidden["actions"]
        registry.async_update_entity(item.entity_id, disabled_by=None)
        assert "private-reading" in json.dumps(await request(bridge, operation, **options))
    finally:
        await bridge.close()


async def test_later_snapshot_chunks_respect_disable_and_password_mode(flow_hass, paired_entry):
    hass = flow_hass
    registry = er.async_get(hass)
    item = registry.async_get_or_create("sensor", "example", "later")
    other, helper = "sensor.first", "input_text.after"
    hass.states.async_set(item.entity_id, "private-reading")
    hass.states.async_set(other, "42")
    hass.states.async_set(helper, "private-text", {"mode": "text"})
    hass.config_entries.async_update_entry(paired_entry, options={VIEW: [item.id, other, helper]})

    class ChangingSocket(Socket):
        async def send_json(self, frame):
            await super().send_json(frame)
            if frame["type"] == "desktop_result":
                registry.async_update_entity(item.entity_id, disabled_by=er.RegistryEntryDisabler.USER)
                hass.states.async_set(helper, "private-new", {"mode": "password"})

    bridge = DesktopBridge(hass, paired_entry, ChangingSocket())
    bindings = [{"entity_id": other}, {"registry_id": item.id}, {"template": "{{ states('input_text.after') }}"}]
    try:
        with patch.object(bridge, "_chunks", lambda rows: ([row] for row in rows)):
            await request(bridge, "subscribe", bindings=bindings)
        frames = bridge.ws.frames
        assert len(frames) == 3 and frames[-1]["snapshot_complete"]
        assert frames[0]["rows"][0]["state"] == "42"
        assert "private-" not in json.dumps(frames)
        assert not frames[1]["rows"][0]["available"]
    finally:
        await bridge.close()


@pytest.mark.parametrize("old_first", [True, False])
async def test_deleted_registry_watch_does_not_shadow_reused_name(flow_hass, paired_entry, old_first):
    registry = er.async_get(flow_hass)
    old = registry.async_get_or_create("sensor", "example", "old", suggested_object_id="front_door")
    name = old.entity_id
    registry.async_remove(name)
    current = registry.async_get_or_create("sensor", "example", "new", suggested_object_id="front_door")
    assert current.entity_id == name and current.id != old.id
    flow_hass.config_entries.async_update_entry(paired_entry, options={VIEW: [current.id], VIEW_ALL: False})
    flow_hass.states.async_set(name, "42")
    bridge = DesktopBridge(flow_hass, paired_entry, Socket())
    try:
        bindings = [{"entity_id": name, "registry_id": old.id}, {"entity_id": name}]
        if not old_first:
            bindings.reverse()
        result = await request(bridge, "subscribe", bindings=bindings)
        assert result["ok"]
        stale, live = result["rows"] if old_first else reversed(result["rows"])
        assert stale["registry_id"] == old.id and not stale["available"]
        assert "entity_id" not in stale
        assert live["registry_id"] == current.id and live["entity_id"] == name
        assert live["state"] == "42" and live["available"]
    finally:
        await bridge.close()


async def test_picker_keeps_legacy_name_grant_only_for_matching_identity(flow_hass, paired_entry):
    hass = flow_hass
    registry = er.async_get(hass)
    name = "light.existing"
    hass.config_entries.async_update_entry(paired_entry, options={CONTROL: [name], VIEW_ALL: False})
    lamp = registry.async_get_or_create("light", "example", "first", suggested_object_id="existing")
    assert lamp.entity_id == name
    hass.states.async_set(name, "off")
    calls = []

    async def switch_on(call):
        calls.append(call.data["entity_id"])

    hass.services.async_register("light", "turn_on", switch_on)
    bridge = DesktopBridge(hass, paired_entry, Socket())
    try:
        row, = (await request(bridge, "search", continuous=True))["rows"]
        # The desktop picker round-trips both fields from each search result.
        binding = {key: row[key] for key in ("entity_id", "registry_id")}
        assert binding == {"entity_id": name, "registry_id": lamp.id}
        current, = (await request(bridge, "subscribe", bindings=[binding]))["rows"]
        assert current["available"] and current["state"] == "off"
        assert (await request(bridge, "action", action="light.turn_on", binding=binding))["ok"]
        assert len(calls) == 1
        other = registry.async_get_or_create("light", "example", "different")
        hass.states.async_set(other.entity_id, "off")
        for mismatch in (binding | {"entity_id": other.entity_id}, binding | {"registry_id": other.id}):
            assert not (await request(bridge, "action", action="light.turn_on", binding=mismatch))["ok"]
        registry.async_remove(name)
        hass.states.async_remove(name)
        replacement = registry.async_get_or_create("light", "example", "second", suggested_object_id="existing")
        assert replacement.entity_id == name and replacement.id != lamp.id
        hass.states.async_set(name, "on")
        stale, = (await request(bridge, "subscribe", bindings=[binding]))["rows"]
        assert not stale["available"]
        assert not (await request(bridge, "action", action="light.turn_on", binding=binding))["ok"]
        assert len(calls) == 1
    finally:
        await bridge.close()


async def test_entity_name_grant_still_matches_the_same_registry_item(flow_hass, paired_entry):
    hass = flow_hass
    registry = er.async_get(hass)
    item = registry.async_get_or_create("sensor", "example", "existing")
    hass.states.async_set(item.entity_id, "27")
    # A selection made before this integration started supplying a registry ID.
    hass.config_entries.async_update_entry(paired_entry, options={VIEW: [item.entity_id]})
    bridge = DesktopBridge(hass, paired_entry, Socket())
    try:
        row, = (await request(bridge, "subscribe", bindings=[{"entity_id": item.entity_id}]))["rows"]
        assert row["registry_id"] == item.id and row["state"] == "27"
        async with bridge.send_lock:
            pending = asyncio.create_task(request(bridge, "search"))
            await asyncio.sleep(0)
            assert not pending.done()
            registry.async_remove(item.entity_id)
            hass.states.async_remove(item.entity_id)
            replacement = registry.async_get_or_create(
                "sensor", "example", "replacement", suggested_object_id=item.entity_id.split(".", 1)[1])
            assert replacement.entity_id == item.entity_id and replacement.id != item.id
            hass.states.async_set(replacement.entity_id, "93")
        result = await pending
        assert result["ok"] and all(r.get("state") not in ("27", "93") for r in result["rows"])
    finally:
        await bridge.close()


async def test_template_privacy_during_socket_lock_handoff(flow_hass, paired_entry):
    hass = flow_hass
    helper, sensor = "input_text.handoff", "sensor.handoff"
    hass.states.async_set(helper, "private-text", {"mode": "text"})
    hass.states.async_set(sensor, "42")
    hass.config_entries.async_update_entry(paired_entry, options={VIEW: [helper, sensor]})

    class ChangingSocket(Socket):
        async def send_json(self, frame):
            await super().send_json(frame)
            if frame["id"] == "previous":
                hass.states.async_set(helper, "private-new", {"mode": "password"})

    bridge = DesktopBridge(hass, paired_entry, ChangingSocket())
    queued = asyncio.Event()

    async def earlier_frame():
        queued.set()
        await bridge._send({"type": "desktop_result", "id": "previous", "ok": True})

    try:
        async with bridge.send_lock:
            earlier = asyncio.create_task(earlier_frame())
            await queued.wait()
            assert not earlier.done()
        # The lock has been released but its first waiter still has priority.
        assert not bridge.send_lock.locked()
        with patch.object(desktop_templates, "render", wraps=desktop_templates.render) as render:
            reply = await request(bridge, "subscribe", bindings=[
                {"template": "{{ states('input_text.handoff') }}"},
                {"template": "{{ states('sensor.handoff') }}"},
            ])
            assert render.call_count == 2
        await earlier
        assert bridge.ws.frames[0]["id"] == "previous" and reply["snapshot_complete"]
        assert "private-" not in json.dumps(reply)
        # states() renders HA's masked value successfully. The template
        # is valid even though the helper's contents are unavailable.
        assert [row["state"] for row in reply["rows"]] == ["unavailable", "42"]
    finally:
        await bridge.close()


@pytest.mark.parametrize("query", ["", "neighbour"])
async def test_search_drops_disabled_menu_sources_while_waiting(flow_hass, paired_entry, query):
    hass = flow_hass
    await ar.async_load(hass)
    areas = ar.async_get(hass)
    private, public = areas.async_create("Private room"), areas.async_create("Studio")
    registry = er.async_get(hass)
    light = registry.async_get_or_create("light", "example", "private_lamp")
    sensor = registry.async_get_or_create("sensor", "example", "neighbour")
    registry.async_update_entity(light.entity_id, area_id=private.id)
    registry.async_update_entity(sensor.entity_id, area_id=public.id)
    hass.states.async_set(light.entity_id, "on")
    hass.states.async_set(sensor.entity_id, "42", {"friendly_name": "Neighbour"})
    hass.config_entries.async_update_entry(paired_entry, options={VIEW: [light.id, sensor.id]})
    bridge = DesktopBridge(hass, paired_entry, Socket())
    ready = asyncio.Event()
    send = bridge._send

    async def pause(message, **kwargs):
        assert len(message["areas"]) == 2 and "light" in message["domains"]
        assert len(message["rows"]) == (1 if query else 2)
        ready.set()
        await send(message, **kwargs)

    try:
        with patch.object(bridge, "_send", side_effect=pause):
            async with bridge.send_lock:
                pending = asyncio.create_task(request(bridge, "search", query=query))
                await asyncio.wait_for(ready.wait(), 1)
                registry.async_update_entity(light.entity_id, disabled_by=er.RegistryEntryDisabler.USER)
            result = await pending
        assert result["areas"] == [{"id": public.id, "name": "Studio"}]
        assert result["total"] == result["shared_total"] == 1
        assert result["domains"] == ["sensor"]
        assert light.id not in json.dumps(result) and light.entity_id not in json.dumps(result)
        row, = result["rows"]
        assert row["entity_id"] == sensor.entity_id and row["state"] == "42"
        registry.async_update_entity(light.entity_id, disabled_by=None)
        fresh = await request(bridge, "search", query=query)
        assert len(fresh["areas"]) == 2 and fresh["domains"] == ["light", "sensor"]

        # A pending result must not label the lamp with a room it has left.
        ready.clear()
        with patch.object(bridge, "_send", side_effect=pause):
            async with bridge.send_lock:
                pending = asyncio.create_task(request(bridge, "search", query=query))
                await asyncio.wait_for(ready.wait(), 1)
                registry.async_update_entity(light.entity_id, area_id=public.id)
            moved = await pending
        assert private.name not in json.dumps(moved) and private.id not in json.dumps(moved)
        assert moved["areas"] == [{"id": public.id, "name": "Studio"}]
        assert moved["shared_total"] == 2
        current = await request(bridge, "search", area=public.id)
        assert len(current["rows"]) == 2 and all(row["area_id"] == public.id for row in current["rows"])
    finally:
        await bridge.close()


def _replace_registered_entity(hass, item):
    registry = er.async_get(hass)
    registry.async_remove(item.entity_id)
    hass.states.async_remove(item.entity_id)
    domain, name = item.entity_id.split(".", 1)
    other = registry.async_get_or_create(domain, "example", "replacement", suggested_object_id=name)
    assert other.entity_id == item.entity_id and other.id != item.id
    hass.states.async_set(other.entity_id, "off" if domain == "light" else "93")
    return other


async def test_queued_watch_cannot_inherit_a_new_grant(flow_hass, paired_entry):
    """A replacement can wait behind the previous snapshot's socket write."""
    hass = flow_hass
    entity = "sensor.newly_shared"
    hass.states.async_set(entity, "new reading")
    options = {VIEW: [], VIEW_ALL: False, DESKTOP_ACCESS: "view"}
    hass.config_entries.async_update_entry(paired_entry, options=options)
    bridge = DesktopBridge(hass, paired_entry, Socket())
    first, second = uuid.uuid4().hex, uuid.uuid4().hex
    try:
        async with bridge.send_lock:
            await bridge.submit({"op": "subscribe", "id": first, "bindings": []})
            await asyncio.sleep(0)
            assert bridge.initial_snapshot == first
            await bridge.submit({"op": "subscribe", "id": second, "bindings": [{"entity_id": entity}]})
            assert bridge.queued_subscription is not None
            hass.config_entries.async_update_entry(paired_entry, options={**options, VIEW: [entity]})
        await hass.async_block_till_done()
        result, = (row for row in bridge.ws.frames if row["id"] == second)
        assert not result["ok"] and "rows" not in result
        assert entity not in bridge.watched_bindings
        await bridge.submit({"op": "subscribe", "id": uuid.uuid4().hex, "bindings": [{"entity_id": entity}]})
        await hass.async_block_till_done()
        assert bridge.ws.frames[-1]["rows"][0]["state"] == "new reading"
    finally:
        await bridge.close()


@pytest.mark.parametrize("route_only", [False, True])
async def test_active_watch_respects_grant_changes_before_reload(flow_hass, paired_entry, route_only):
    from custom_components.what.coordinator import WhatCoordinator

    hass = flow_hass
    entity = "sensor.watched"
    hass.states.async_set(entity, "first")
    options = {VIEW: [entity], VIEW_ALL: False, DESKTOP_ACCESS: "view",
               "preferred_transport": "api", "direct_address_source": "manual"}
    hass.config_entries.async_update_entry(paired_entry, options=options)
    with patch("custom_components.what.coordinator.async_get_clientsession"):
        coordinator = WhatCoordinator(hass, paired_entry)
    bridge = coordinator._desktop_session(Socket())
    try:
        response = await request(bridge, "subscribe", bindings=[{"entity_id": entity}])
        assert response["rows"][0]["state"] == "first"
        if not route_only:
            hass.config_entries.async_update_entry(paired_entry, options={**options, VIEW: []})
            hass.config_entries.async_update_entry(paired_entry, options=dict(options))
        coordinator._sync_transport_configuration({
            "revision": 2, "preferred": "api", "remote_enabled": True, "mqtt_enabled": False,
        })
        hass.states.async_set(entity, "second")
        async with asyncio.timeout(2):
            while len(bridge.ws.frames) == 1 and bridge.subscription_id:
                await asyncio.sleep(.01)
        if route_only:
            assert bridge.ws.frames[-1]["rows"][0]["state"] == "second"
        else:
            assert not bridge.watched_bindings and not bridge.subscription_id and not bridge.unlisten
            assert bridge.ws.frames == [response]
    finally:
        await bridge.close()


@pytest.mark.parametrize("op", ["action", "search", "subscribe"])
@pytest.mark.parametrize("change", ["standby", "revoke", "restore", "restore_then_route"])
async def test_pending_desktop_work_distinguishes_grants_from_routes(flow_hass, paired_entry, op, change):
    from custom_components.what.coordinator import WhatCoordinator

    hass = flow_hass
    lamp = er.async_get(hass).async_get_or_create("light", "example", "kitchen")
    hass.states.async_set(lamp.entity_id, "off")
    options = {CONTROL: [lamp.id], VIEW_ALL: False, "preferred_transport": "api",
               "remote_enabled": False, "mqtt_enabled": False, "direct_address_source": "manual"}
    hass.config_entries.async_update_entry(paired_entry, options=options)
    with patch("custom_components.what.coordinator.async_get_clientsession"):
        coordinator = WhatCoordinator(hass, paired_entry)
    bridge = coordinator._desktop_session(Socket())
    binding = {"entity_id": lamp.entity_id}
    calls = []

    @callback
    def record(call):
        calls.append(call.data["entity_id"])

    hass.services.async_register("light", "turn_on", record)
    message = {"op": op, "id": uuid.uuid4().hex}
    if op == "action":
        message.update(binding=binding, action="light.turn_on")
    elif op == "subscribe":
        message.update(bindings=[binding])
    else:
        message.update(query="kitchen", kind="all", continuous=True)

    started, release = asyncio.Event(), asyncio.Event()
    refresh = bridge._refresh_scripts

    async def pause(revision):
        started.set()
        await release.wait()
        await refresh(revision)

    try:
        with patch.object(bridge, "_refresh_scripts", pause):
            await bridge.submit(message)
            await asyncio.wait_for(started.wait(), 2)
            if change != "standby":
                hass.config_entries.async_update_entry(paired_entry, options={**options, CONTROL: []})
                if change != "revoke":
                    hass.config_entries.async_update_entry(paired_entry, options=options)
            if change in ("standby", "restore_then_route"):
                coordinator._sync_transport_configuration({
                    "revision": 2, "preferred": "api", "remote_enabled": True, "mqtt_enabled": False,
                })
                assert paired_entry.options["remote_enabled"] is True
            release.set()
            await hass.async_block_till_done()
        result = next(m for m in bridge.ws.frames if m["id"] == message["id"] and m["type"] == "desktop_result")
        if change == "standby":
            assert result["ok"], result
            if op == "action":
                assert calls == [lamp.entity_id]
            else:
                assert any(row["entity_id"] == lamp.entity_id for row in result["rows"])
        else:
            assert not result["ok"] and not calls
            assert "rows" not in result and not bridge.bindings
    finally:
        release.set()
        await bridge.close()


@pytest.mark.parametrize("binding_kind", ["name", "queued", "registry", "renamed", "unchanged", "lost_id", "gained_id"])
async def test_queued_light_targets_only_the_original_device(flow_hass, paired_entry, binding_kind):
    hass = flow_hass
    registry = er.async_get(hass)
    lamp = registry.async_get_or_create("light", "example", "original")
    if binding_kind == "gained_id":
        registry.async_remove(lamp.entity_id)
    hass.states.async_set(lamp.entity_id, "off")
    hass.config_entries.async_update_entry(paired_entry, options={CONTROL_ALL_LIGHTS: True})
    bridge = DesktopBridge(hass, paired_entry, Socket())
    calls = []

    @callback
    def record(call):
        calls.append(call.data["entity_id"])

    hass.services.async_register("light", "turn_on", record)
    binding = {"entity_id": lamp.entity_id}
    if binding_kind in ("registry", "renamed"):
        binding["registry_id"] = lamp.id
    msg = {"op": "action", "id": uuid.uuid4().hex, "binding": binding, "action": "light.turn_on"}
    started, release = asyncio.Event(), asyncio.Event()
    refresh = bridge._refresh_scripts

    async def delayed_refresh(revision):
        started.set()
        await release.wait()
        await refresh(revision)

    try:
        with patch.object(bridge, "_refresh_scripts", delayed_refresh):
            await bridge.submit(msg)
            if binding_kind != "queued":
                await asyncio.wait_for(started.wait(), 2)
            if binding_kind == "renamed":
                hass.states.async_remove(lamp.entity_id)
                lamp = registry.async_update_entity(lamp.entity_id, new_entity_id="light.new_name")
                hass.states.async_set(lamp.entity_id, "off")
            elif binding_kind == "lost_id":
                registry.async_remove(lamp.entity_id)
                hass.states.async_remove(lamp.entity_id)
                hass.states.async_set(lamp.entity_id, "off")
            elif binding_kind == "gained_id":
                hass.states.async_remove(lamp.entity_id)
                replacement = registry.async_get_or_create("light", "example", "new",
                                                           suggested_object_id=lamp.entity_id.split(".", 1)[1])
                assert replacement.entity_id == lamp.entity_id
                hass.states.async_set(lamp.entity_id, "off")
            elif binding_kind != "unchanged":
                _replace_registered_entity(hass, lamp)
            release.set()
            await hass.async_block_till_done()
        result, = bridge.ws.frames
        if binding_kind in ("renamed", "unchanged"):
            assert result["ok"] and calls == [lamp.entity_id]
        else:
            assert calls == []
            assert not result["ok"]
            # A fresh instruction may intentionally address the new lamp.
            assert (await request(bridge, "action", binding={"entity_id": lamp.entity_id},
                                  action="light.turn_on"))["ok"]
            assert calls == [lamp.entity_id]
    finally:
        release.set()
        await bridge.close()


@pytest.mark.parametrize("stage", ["provider", "socket"])
async def test_history_reply_cannot_follow_a_reused_name(flow_hass, paired_entry, stage):
    hass = flow_hass
    item = er.async_get(hass).async_get_or_create("sensor", "example", "original")
    hass.states.async_set(item.entity_id, "27")
    hass.config_entries.async_update_entry(paired_entry, options={VIEW: [item.entity_id]})
    bridge = DesktopBridge(hass, paired_entry, Socket())
    started, release = asyncio.Event(), asyncio.Event()
    binding = {"entity_id": item.entity_id}

    async def first_history(*args):
        started.set()
        if stage == "provider":
            await release.wait()
        return {"points": [{"value": 27}]}

    try:
        with patch("custom_components.what.desktop_bridge.detail", first_history):
            async with bridge.send_lock:
                pending = asyncio.create_task(request(bridge, "detail", binding=binding, kind="history"))
                await asyncio.wait_for(started.wait(), 2)
                assert not pending.done()
                _replace_registered_entity(hass, item)
                release.set()
            result = await pending
        assert not result["ok"] and "data" not in result
        with patch("custom_components.what.desktop_bridge.detail", return_value={"points": [{"value": 93}]}):
            fresh = await request(bridge, "detail", binding=binding, kind="history")
        assert fresh["ok"] and fresh["data"]["points"] == [{"value": 93}]
    finally:
        release.set()
        await bridge.close()


@pytest.mark.parametrize("operation", ["action", "detail"])
async def test_name_changed_before_the_request_arrives(flow_hass, paired_entry, operation):
    hass = flow_hass
    domain = "light" if operation == "action" else "sensor"
    registry = er.async_get(hass)
    item = registry.async_get_or_create(domain, "example", "first")
    hass.states.async_set(item.entity_id, "off" if domain == "light" else "27")
    binding = {"entity_id": item.entity_id}
    hass.config_entries.async_update_entry(paired_entry, options={DESKTOP_ACCESS: "control"})
    bridge = DesktopBridge(hass, paired_entry, Socket())
    calls = []

    @callback
    def record(call):
        calls.append(call.data["entity_id"])

    hass.services.async_register("light", "turn_on", record)
    msg = {"op": operation, "binding": binding}
    if operation == "action":
        msg["action"] = "light.turn_on"
    else:
        msg["kind"] = "history"

    async def send(expected):
        identifier = uuid.uuid4().hex
        await bridge.submit({**msg, "id": identifier, "expected_registry_id": expected})
        await hass.async_block_till_done()
        return next(reply for reply in bridge.ws.frames if reply["id"] == identifier)

    try:
        # The PC observed the original identity. The replacement has already
        # claimed the name when the request reaches the HA reader.
        new = _replace_registered_entity(hass, item)
        with patch("custom_components.what.desktop_bridge.detail", return_value={"points": []}) as read:
            for expected in (item.id, "", None, [new.id]):
                rejected = await send(expected)
                assert not rejected["ok"] and "data" not in rejected
                assert calls == []
                read.assert_not_awaited()
            assert (await send(new.id))["ok"]
            if operation == "action":
                assert calls == [new.entity_id]
            else:
                read.assert_awaited_once()
            # A correct comparison value never grants access by itself.
            hass.config_entries.async_update_entry(paired_entry, options={VIEW_ALL: False})
            assert not (await send(new.id))["ok"]
            assert (len(calls), read.await_count) == ((1, 0) if operation == "action" else (0, 1))
    finally:
        await bridge.close()
