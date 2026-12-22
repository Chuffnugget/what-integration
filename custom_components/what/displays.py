"""Per-monitor desktop and DDC/CI controls and named whole-PC layouts."""
import aiohttp
from homeassistant.components.button import ButtonEntity
from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.components.select import SelectEntity
from homeassistant.exceptions import HomeAssistantError
from .entity import WhatEntity
from .select_options import option_labels


def _can_control_ddc(coordinator, module):
    return (module.get("ddc_enabled") and module.get("ddc_control_enabled")
            and coordinator.client.commands)


def discover_displays(entry, add, platform):
    coordinator = entry.runtime_data
    seen = set()
    def update():
        module = (coordinator.data or {}).get("displays", {})
        if not module.get("enabled"):
            return
        entities = []
        if platform != "number" and "global" not in seen:
            seen.add("global")
            entities.extend([DisplayLayout(coordinator)] if platform == "select" else
                            [DisplayRecovery(coordinator, "keep"), DisplayRecovery(coordinator, "revert")])
        ddc = platform != "button" and _can_control_ddc(coordinator, module)
        for monitor in module.get("monitors", []):
            identifier = monitor["id"]
            if platform != "number" and identifier not in seen:
                seen.add(identifier)
                entities.append(
                    DisplayMode(coordinator, monitor) if platform == "select" else DisplayPrimary(coordinator, monitor),
                )
            # Probing can finish after the layout arrives. Each feature can also
            # disappear and return independently, e.g. when changing image mode.
            if not ddc or not monitor["connected"] or not monitor["enabled"]:
                continue
            for feature in (("brightness", "contrast") if platform == "number" else ("input",)):
                if feature not in monitor.get("ddc", {}) or (identifier, feature) in seen:
                    continue
                seen.add((identifier, feature))
                entities.append(DisplayLevel(coordinator, monitor, feature) if platform == "number"
                                else DisplayInput(coordinator, monitor))
        if entities:
            add(entities)
    entry.async_on_unload(coordinator.async_add_listener(update))
    update()


class DisplayEntity(WhatEntity):
    _attr_icon = "mdi:monitor"
    def __init__(self, coordinator, identifier, name, monitor=None):
        super().__init__(coordinator, "windows_displays_" + identifier, name)
        self.monitor_id = monitor
    @property
    def module(self):
        return (self.coordinator.data or {}).get("displays", {})
    @property
    def monitor(self):
        return next((m for m in self.module.get("monitors", []) if m["id"] == self.monitor_id), None)
    @property
    def ready(self):
        return bool(self.coordinator.last_update_success and self.module.get("enabled") and self.module.get("available")
                    and not self.module.get("busy") and not self.module.get("pending")
                    and (self.monitor_id is None or self.monitor is not None))
    @property
    def available(self):
        return self.ready and self.module.get("control_enabled", False)
    @property
    def extra_state_attributes(self):
        result = {
            "status": self.module.get("status"),
            "confirmation_pending": self.module.get("pending", False),
        }
        if self.monitor:
            result.update(
                {key: self.monitor[key] for key in ("connected", "enabled", "primary", "width", "height", "refresh", "x", "y", "rotation")},
            )
        return result
    def _handle_coordinator_update(self):
        availability = bool(self.available)
        if ("displays" in getattr(self.coordinator, "changed_modules", {"displays"})
                or availability != getattr(self, "_previous_available", None)
                or getattr(self.coordinator, "force_entity_update", False)):
            self._previous_available = availability
            self.async_write_ha_state()
    async def send(self, **args):
        if not self.available:
            if args.get("operation") == "ddc":
                raise HomeAssistantError(
                    "Check that the monitor is active and that WHAT allows Home Assistant to control DDC/CI.",
                    translation_domain="what", translation_key="monitor_ddc_unavailable",
                )
            raise HomeAssistantError(
                "Enable Displays and its Home Assistant control permission on the PC; resolve any interrupted/failed display change first",
                translation_domain="what",
                translation_key="enable_displays_and_its_ha_control_permission_on_the",
            )
        try:
            await self.coordinator.client.command("display", args, timeout=30)
        except (ConnectionError, OSError, TimeoutError, aiohttp.ClientError) as err:
            raise HomeAssistantError(
                (
                    str(err)
                    or "Display command timed out; not retried. Check the PC and its recovery notice."
                ),
            ) from err


class DisplayDdcControl(DisplayEntity):
    """Use a separate permission from desktop layout control."""

    def __init__(self, coordinator, monitor, feature):
        label = "input source" if feature == "input" else feature
        super().__init__(coordinator, f"{monitor['id']}_{feature}", f"{monitor['name']} {label}", monitor["id"])
        self.feature = feature

    @property
    def settings(self):
        return (self.monitor or {}).get("ddc", {})

    @property
    def available(self):
        monitor = self.monitor
        return bool(self.ready and _can_control_ddc(self.coordinator, self.module)
                    and not self.module.get("ddc_busy") and monitor["connected"] and monitor["enabled"]
                    and self.feature in self.settings)

    async def set_feature(self, value):
        await self.send(operation="ddc", monitor=self.monitor_id, feature=self.feature, value=value)


class DisplayLevel(DisplayDdcControl, NumberEntity):
    _attr_native_unit_of_measurement = "%"
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_mode = NumberMode.SLIDER

    def __init__(self, coordinator, monitor, feature):
        super().__init__(coordinator, monitor, feature)
        self._attr_icon = "mdi:brightness-6" if feature == "brightness" else "mdi:contrast-circle"

    @property
    def native_value(self):
        return self.settings.get(self.feature)

    async def async_set_native_value(self, value):
        if type(value) not in (int, float) or not 0 <= value <= 100 or value != int(value):
            raise HomeAssistantError(
                "Use a whole percentage from 0 to 100.",
                translation_domain="what", translation_key="monitor_ddc_invalid_level",
            )
        await self.set_feature(int(value))


class DisplayInput(DisplayDdcControl, SelectEntity):
    _attr_icon = "mdi:video-input-hdmi"

    def __init__(self, coordinator, monitor):
        super().__init__(coordinator, monitor, "input")

    @property
    def choices(self):
        return option_labels((item["label"], str(item["value"])) for item in self.settings.get("inputs", []))

    @property
    def options(self):
        return list(self.choices)

    @property
    def current_option(self):
        current = self.settings.get("input")
        return next((label for label, code in self.choices.items() if int(code) == current), None)

    async def async_select_option(self, option):
        code = self.choices.get(option)
        if code is None:
            raise HomeAssistantError(
                "This monitor input is no longer available.",
                translation_domain="what", translation_key="monitor_ddc_invalid_input",
            )
        await self.set_feature(int(code))


class DisplayMode(DisplayEntity, SelectEntity):
    def __init__(self, coordinator, monitor):
        super().__init__(
            coordinator,
            monitor["id"] + "_mode",
            monitor["name"] + " desktop mode",
            monitor["id"],
        )
    @property
    def choices(self):
        return {"Disconnected": {"operation": "disconnect"}, "Extended": {"operation": "extend"},
                **{"Mirror " + m["name"]: {"operation": "mirror", "source": m["id"]}
                   for m in self.module.get("monitors", []) if m["id"] != self.monitor_id and m["enabled"]}}
    @property
    def options(self):
        return list(self.choices)
    @property
    def current_option(self):
        monitor = self.monitor
        if monitor is None:
            return None
        if not monitor["enabled"]:
            return "Disconnected"
        for m in self.module.get("monitors", []):
            if m["enabled"] and m["id"] != self.monitor_id and m["group"] == monitor["group"]:
                return "Mirror " + m["name"]
        return "Extended"
    async def async_select_option(self, option):
        if option not in self.choices:
            raise HomeAssistantError(
                "This monitor mode is no longer available",
                translation_domain="what",
                translation_key="this_monitor_mode_is_no_longer_available",
            )
        await self.send(monitor=self.monitor_id, **self.choices[option])


class DisplayPrimary(DisplayEntity, ButtonEntity):
    def __init__(self, coordinator, monitor):
        super().__init__(
            coordinator,
            monitor["id"] + "_primary",
            monitor["name"] + " make primary",
            monitor["id"],
        )
    @property
    def available(self):
        return super().available and self.monitor["enabled"] and not self.monitor["primary"]
    async def async_press(self):
        await self.send(operation="primary", monitor=self.monitor_id)


class DisplayLayout(DisplayEntity, SelectEntity):
    def __init__(self, coordinator):
        super().__init__(coordinator, "layout", "Display layout")
    @property
    def choices(self):
        return {l["name"]: l["id"] for l in self.module.get("layouts", []) if l["available"]}
    @property
    def options(self):
        return list(self.choices)
    @property
    def available(self):
        return super().available and bool(self.choices)
    @property
    def current_option(self):
        return next(
            (name for name, identifier in self.choices.items() if identifier == self.module.get("active_layout")),
            None,
        )
    async def async_select_option(self, option):
        if option not in self.choices:
            raise HomeAssistantError(
                "Layout is missing or a required monitor is disconnected",
                translation_domain="what",
                translation_key="layout_is_missing_or_a_required_monitor_is_disconnected",
            )
        await self.send(operation="restore", layout_id=self.choices[option])


class DisplayRecovery(DisplayEntity, ButtonEntity):
    def __init__(self, coordinator, operation):
        super().__init__(
            coordinator,
            operation,
            "Keep display layout" if operation == "keep" else "Restore previous display layout",
        )
        self.operation = operation
    @property
    def available(self):
        return bool(self.coordinator.last_update_success and self.module.get("enabled") and self.module.get("control_enabled")
                    and self.module.get("pending") and not self.module.get("busy"))
    async def async_press(self):
        await self.send(operation=self.operation)
