import asyncio
import copy
import importlib
import sys
import types
from unittest.mock import AsyncMock
import pytest
from test_protocol import SNAPSHOT
from what_under_test.protocol import validate_message, ProtocolError

A, B = "a" * 24, "b" * 24
LAYOUT = "12345678-1234-1234-1234-123456789abc"

def monitor(identifier, x=0):
    return {"id": identifier, "name": "Monitor " + identifier[-6:], "group": identifier, "connected": True, "enabled": True,
            "primary": x == 0, "mode": "extended", "width": 1920, "height": 1080, "x": x, "y": 0, "rotation": 1, "refresh": 60.0}

DISPLAYS = {"enabled": True, "available": True, "control_enabled": True, "busy": False, "pending": False, "status": "Connected",
            "monitors": [monitor(A), monitor(B, 1920)], "layouts": [{"id": LAYOUT, "name": "Desk", "available": True}], "active_layout": LAYOUT}

DDC = {"brightness": 20, "contrast": 60, "input": 17,
       "inputs": [{"value": 17, "label": "HDMI 1"}, {"value": 15, "label": "DisplayPort 1"}]}


@pytest.mark.parametrize("settings", [
    None, [], {"brightness": -1}, {"brightness": True}, {"contrast": 101}, {"contrast": 1.5},
    {"input": 17}, {"inputs": DDC["inputs"]}, DDC | {"input": 16}, DDC | {"input": True},
    DDC | {"inputs": [DDC["inputs"][0]] * 2}, DDC | {"inputs": [DDC["inputs"][0], None]},
    DDC | {"inputs": DDC["inputs"] + [{"value": 0, "label": "Invalid"}]},
    DDC | {"inputs": DDC["inputs"] + [{"value": 256, "label": "Invalid"}]},
    DDC | {"inputs": DDC["inputs"] + [{"value": True, "label": "Invalid"}]},
    DDC | {"inputs": DDC["inputs"] + [{"value": 1, "label": " "}]},
    DDC | {"inputs": DDC["inputs"] + [{"value": 1, "label": "x" * 129}]},
    DDC | {"inputs": [{"value": n, "label": str(n)} for n in range(1, 34)]},
])
def test_invalid_monitor_ddc_metadata(settings):
    data = copy.deepcopy(DISPLAYS)
    data["monitors"][0]["ddc"] = settings
    with pytest.raises(ProtocolError):
        validate_message(copy.deepcopy(SNAPSHOT) | {"displays": data}, "snapshot")


@pytest.mark.parametrize("flag", ["ddc_enabled", "ddc_control_enabled", "ddc_busy"])
def test_ddc_flags_require_booleans(flag):
    with pytest.raises(ProtocolError):
        validate_message(copy.deepcopy(SNAPSHOT) | {"displays": DISPLAYS | {flag: 1}}, "snapshot")


@pytest.mark.parametrize(
    "bad",
    [None, "boolean", "duplicate", "identity", "mode", "refresh", "geometry", "layout", "active", "name"],
)
def test_display_metadata(bad):
    data = copy.deepcopy(DISPLAYS)
    if bad == "boolean":
        data["enabled"] = 1
    if bad == "duplicate":
        data["monitors"].append(data["monitors"][0])
    if bad == "identity":
        data["monitors"][0]["id"] = "DISPLAY1"
    if bad == "mode":
        data["monitors"][0]["mode"] = "arbitrary"
    if bad == "refresh":
        data["monitors"][0]["refresh"] = float("nan")
    if bad == "geometry":
        data["monitors"][0]["x"] = False
    if bad == "layout":
        data["layouts"][0]["available"] = "false"
    if bad == "active":
        data["active_layout"] = "missing"
    if bad == "name":
        data["layouts"][0]["name"] = "x" * 65
    if bad:
        with pytest.raises(ProtocolError):
            validate_message(copy.deepcopy(SNAPSHOT) | {"displays": data}, "snapshot")
    else:
        assert validate_message(copy.deepcopy(SNAPSHOT) | {"displays": data}, "snapshot")["displays"] == data

@pytest.mark.parametrize("value", [[], {}, None, True, 12, [LAYOUT]])
def test_active_layout_requires_string(value):
    data = copy.deepcopy(DISPLAYS)
    data["active_layout"] = value
    with pytest.raises(ProtocolError):
        validate_message(copy.deepcopy(SNAPSHOT) | {"displays": data}, "snapshot")


@pytest.fixture
def display_module(monkeypatch):
    class Base:
        def __init__(self, c, identifier, name):
            self.coordinator = c
            self.unique_id = identifier
        def async_write_ha_state(self):
            pass
    class Select:
        pass
    class Number:
        pass
    class Button:
        pass
    class Error(Exception):
        def __init__(self, *args, **kwargs):
            super().__init__(*args)
            self.__dict__.update(kwargs)
    for name, values in {"homeassistant": {}, "homeassistant.components": {},
        "homeassistant.components.number": {"NumberEntity": Number, "NumberMode": types.SimpleNamespace(SLIDER="slider")},
        "homeassistant.components.select": {"SelectEntity": Select}, "homeassistant.components.button": {"ButtonEntity": Button},
        "homeassistant.exceptions": {"HomeAssistantError": Error}, "what_under_test.entity": {"WhatEntity": Base}}.items():
        m = types.ModuleType(name)
        m.__dict__.update(values)
        monkeypatch.setitem(sys.modules, name, m)
    name = "what_under_test.displays"
    monkeypatch.delitem(sys.modules, name, raising=False)
    try:
        yield importlib.import_module(name)
    finally:
        sys.modules.pop(name, None)


def test_display_entities(display_module):
    d = display_module
    Error = d.HomeAssistantError
    async def run():
        listeners = []
        entities = []
        c = types.SimpleNamespace(data={"displays": copy.deepcopy(DISPLAYS)}, last_update_success=True,
            client=types.SimpleNamespace(command=AsyncMock()), async_add_listener=lambda cb: listeners.append(cb))
        entry = types.SimpleNamespace(runtime_data=c, async_on_unload=lambda cb: None)
        d.discover_displays(entry, entities.extend, "select")
        assert len(entities) == 3
        listeners[0]()
        assert len(entities) == 3
        layout, first, second = entities
        writes = []
        first.async_write_ha_state = lambda: writes.append(True)
        c.changed_modules = {"displays"}
        first._handle_coordinator_update()
        c.changed_modules = set()
        first._handle_coordinator_update()
        assert len(writes) == 1  # Unrelated sensor deltas do not write display state.
        c.last_update_success = False
        first._handle_coordinator_update()
        assert len(writes) == 2  # Availability transitions must still propagate.
        c.last_update_success = True
        assert layout.current_option == "Desk" and first.current_option == "Extended"
        assert first.extra_state_attributes["rotation"] == 1
        await second.async_select_option("Mirror Monitor aaaaaa")
        c.client.command.assert_awaited_with(
            "display",
            {"operation": "mirror", "monitor": B, "source": A},
            timeout=30,
        )
        assert second.current_option == "Extended" # State changes only on confirmed readback.
        await layout.async_select_option("Desk")
        c.client.command.assert_awaited_with(
            "display",
            {"operation": "restore", "layout_id": LAYOUT},
            timeout=30,
        )
        c.data["displays"]["pending"] = True
        assert not second.available and not layout.available
        keep = d.DisplayRecovery(c, "keep")
        assert keep.available
        await keep.async_press()
        c.client.command.assert_awaited_with("display", {"operation": "keep"}, timeout=30)
        c.data["displays"]["control_enabled"] = False
        assert not keep.available
        with pytest.raises(Error):
            await keep.async_press()
        c.data["displays"] |= {"control_enabled": True, "pending": False}
        c.data["displays"]["monitors"] = [monitor(A)]
        assert not second.available and "Mirror Monitor bbbbbb" not in first.options
        c.data["displays"]["layouts"][0]["available"] = False
        assert not layout.available and not layout.options
        c.data["displays"]["enabled"] = False
        assert not first.available
    asyncio.run(run())


def test_ddc_discovery_commands_and_permissions(display_module):
    d = display_module
    listeners, numbers, selects, buttons = [], [], [], []
    module = copy.deepcopy(DISPLAYS)
    client = types.SimpleNamespace(command=AsyncMock(), commands=True)
    coordinator = types.SimpleNamespace(data={"displays": module}, last_update_success=True,
                                        client=client, async_add_listener=listeners.append)
    entry = types.SimpleNamespace(runtime_data=coordinator, async_on_unload=lambda cb: None)
    for platform, entities in (("number", numbers), ("select", selects), ("button", buttons)):
        d.discover_displays(entry, entities.extend, platform)

    def update():
        for listener in listeners:
            listener()

    # Start on a legacy PC. Permissions and individual capabilities arrive later.
    assert not numbers and len(selects) == 3 and len(buttons) == 4
    monitor_a, monitor_b = module["monitors"]
    monitor_a["ddc"] = copy.deepcopy(DDC)
    module.update(ddc_enabled=True, control_enabled=False)
    update()
    assert not numbers and len(selects) == 3
    module["ddc_control_enabled"] = True
    update()
    monitor_b.update(name=monitor_a["name"], ddc={"brightness": 0})
    update()
    update()
    assert len(numbers) == 3 and len(selects) == 4 and len(buttons) == 4
    assert validate_message(copy.deepcopy(SNAPSHOT) | {"displays": module}, "snapshot")["displays"] == module
    brightness, contrast, second = numbers
    source = selects[-1]
    assert brightness.unique_id == f"windows_displays_{A}_brightness"
    assert contrast.unique_id == f"windows_displays_{A}_contrast"
    assert source.unique_id == f"windows_displays_{A}_input"
    assert second.unique_id == f"windows_displays_{B}_brightness"
    assert all(item.available for item in (brightness, contrast, source, second))
    assert not selects[1].available  # Layout permission is independent.
    assert [n.native_value for n in numbers] == [20, 60, 0]
    assert source.current_option == "HDMI 1" and source.options == ["HDMI 1", "DisplayPort 1"]

    async def run():
        for control, value, expected in ((brightness, 0.0, 0), (contrast, 100, 100),
                                         (second, 30.0, 30), (source, "DisplayPort 1", 15)):
            if control is source:
                await source.async_select_option(value)
            else:
                await control.async_set_native_value(value)
            client.command.assert_awaited_once_with(
                "display", {"operation": "ddc", "monitor": control.monitor_id,
                            "feature": control.feature, "value": expected}, timeout=30)
            assert type(client.command.await_args.args[1]["value"]) is int
            client.command.reset_mock()
        assert brightness.native_value == 20 and source.current_option == "HDMI 1"
        monitor_a["ddc"].update(brightness=1, input=15)
        assert brightness.native_value == 1 and source.current_option == "DisplayPort 1"
        for value in (True, "20", 10.1, -2, 101, float("inf"), float("nan")):
            with pytest.raises(d.HomeAssistantError):
                await brightness.async_set_native_value(value)
        with pytest.raises(d.HomeAssistantError):
            await source.async_select_option("HDMI 2")
        for row, key, value in (
            (module, "enabled", False), (module, "available", False), (module, "busy", True),
            (module, "pending", True), (module, "ddc_busy", True), (module, "ddc_enabled", False),
            (module, "ddc_control_enabled", False), (monitor_a, "enabled", False),
            (monitor_a, "connected", False), (client.__dict__, "commands", False),
            (coordinator.__dict__, "last_update_success", False),
        ):
            old = row.get(key, False)
            row[key] = value
            assert not source.available and not brightness.available
            with pytest.raises(d.HomeAssistantError):
                await brightness.async_set_native_value(75)
            with pytest.raises(d.HomeAssistantError):
                await source.async_select_option("HDMI 1")
            row[key] = old
        del monitor_a["ddc"]["contrast"]
        assert not contrast.available and brightness.available
        module["monitors"] = [monitor_b]
        assert second.available and not brightness.available and not source.options
        with pytest.raises(d.HomeAssistantError):
            await brightness.async_set_native_value(75)
        client.command.assert_not_awaited()
        module["monitors"].append(monitor_a)
        monitor_a["ddc"] = copy.deepcopy(DDC)
        update()
        assert len(numbers) == 3 and contrast.available
        # Vendor aliases must never collapse two physical input codes.
        for item in monitor_a["ddc"]["inputs"]:
            item["label"] = "HDMI"
        assert len(source.options) == len(set(source.options)) == 2
        client.command.side_effect = TimeoutError()
        with pytest.raises(d.HomeAssistantError):
            await source.async_select_option(source.options[1])
        client.command.assert_awaited_once_with(
            "display", {"operation": "ddc", "monitor": A, "feature": "input", "value": 15}, timeout=30)
    asyncio.run(run())
