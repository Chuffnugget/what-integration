"""Channel controls advertised by a paired Voicemeeter mixer."""
from __future__ import annotations

import aiohttp
from homeassistant.components.number import NumberEntity
from homeassistant.components.select import SelectEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError

from .entity import WhatEntity
from .select_options import option_labels


class MixerControl(WhatEntity):
    def __init__(self, coordinator, key, row):
        self.key = key
        self._last_row = row
        self._last_state = None
        # Potato alone has 64 per-strip routing switches. Register the full
        # catalogue so users can enable the advanced controls they actually use.
        self._attr_entity_registry_enabled_default = key[1] in {
            "gain", "mute", "solo", "eq_low", "eq_mid", "eq_high", "bus_mode",
        }
        super().__init__(coordinator, f"voicemeeter_control_{key[0]}_{key[1]}", f"{row[0]} {row[1]['name']}")

    @property
    def row(self):
        row = self.coordinator.voicemeeter_controls.get(self.key)
        return row if row and row[1]["type"] == self.kind else None

    @property
    def descriptor(self):
        # HA also queries number limits and names while the mixer is offline.
        return (self.row or self._last_row)[1]

    @property
    def name(self):
        channel, control = self.row or self._last_row
        return f"{channel} {control['name']}"

    @property
    def available(self):
        return self.coordinator.last_update_success and self.row is not None

    async def send(self, value, *, parameter=None):
        if not self.available:
            raise HomeAssistantError("Voicemeeter control is unavailable on this PC")
        try:
            await self.coordinator.client.command("voicemeeter", {
                "channel": self.key[0], "parameter": parameter or self.key[1], "value": value}, timeout=12)
        except (ConnectionError, OSError, TimeoutError, aiohttp.ClientError) as err:
            raise HomeAssistantError(str(err) or "Voicemeeter did not confirm the change") from err

    @callback
    def _handle_coordinator_update(self):
        connected = self.coordinator.last_update_success
        if (self._last_state is not None and connected == self._last_state[0]
                and not self.coordinator.force_entity_update and "voicemeeter" not in self.coordinator.changed_modules):
            return
        row = self.row
        if row is not None:
            self._last_row = row
        state = (connected, row)
        if self.coordinator.force_entity_update or state != self._last_state:
            self._last_state = state
            self.async_write_ha_state()


class MixerNumber(MixerControl, NumberEntity):
    kind = "number"
    _attr_icon = "mdi:tune-vertical"

    @property
    def native_min_value(self):
        return self.descriptor["min"]

    @property
    def native_max_value(self):
        return self.descriptor["max"]

    @property
    def native_step(self):
        return self.descriptor["step"]

    @property
    def native_unit_of_measurement(self):
        return self.descriptor.get("unit") or None

    @property
    def native_value(self):
        row = self.row
        return row[1]["value"] if row else None

    async def async_set_native_value(self, value):
        if type(value) not in (int, float) or not self.native_min_value <= value <= self.native_max_value:
            raise HomeAssistantError(f"Voicemeeter value must be between {self.native_min_value} and {self.native_max_value}")
        await self.send(value)


class MixerSwitch(MixerControl, SwitchEntity):
    kind = "switch"

    @property
    def icon(self):
        return "mdi:volume-mute" if self.key[1] == "mute" else "mdi:tune"

    @property
    def is_on(self):
        row = self.row
        return row[1]["value"] if row else None

    async def async_turn_on(self, **kwargs):
        await self.send(True)

    async def async_turn_off(self, **kwargs):
        await self.send(False)


class MixerBusMode(MixerControl, SelectEntity):
    kind = "select"
    _attr_icon = "mdi:audio-input-stereo-minijack"

    @property
    def choices(self):
        return option_labels(self.descriptor["modes"])

    @property
    def options(self):
        return list(self.choices)

    @property
    def current_option(self):
        row = self.row
        if row is None:
            return None
        return next((name for name, key in self.choices.items() if key == row[1]["value"]), None)

    async def async_select_option(self, option):
        parameter = self.choices.get(option)
        if parameter is None:
            raise HomeAssistantError("Voicemeeter bus mode is no longer available")
        await self.send(True, parameter=parameter)


def discover_controls(entry, async_add_entities, entity_class):
    coordinator = entry.runtime_data
    known = set()

    @callback
    def update(initial=False):
        if not initial and not coordinator.force_entity_update and "voicemeeter" not in coordinator.changed_modules:
            return
        additions = []
        for key, row in coordinator.voicemeeter_controls.items():
            if key not in known and row[1]["type"] == entity_class.kind:
                known.add(key)
                additions.append(entity_class(coordinator, key, row))
        if additions:
            async_add_entities(additions)

    entry.async_on_unload(coordinator.async_add_listener(update))
    update(initial=True)
