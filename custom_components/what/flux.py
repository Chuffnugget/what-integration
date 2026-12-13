"""f.lux actions granted by the PC on the active WHAT connection."""
import aiohttp
from homeassistant.components.button import ButtonEntity
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError

from .entity import WhatEntity
from .protocol import FLUX_OPERATIONS


def _available_actions(coordinator):
    state = (coordinator.data or {}).get("flux", {})
    if (coordinator.last_update_success and coordinator.client.commands
            and state.get("extended_enabled") and state.get("control_enabled") and state.get("available")):
        return state.get("actions", ())
    return ()


def discover_flux(entry, async_add_entities):
    coordinator = entry.runtime_data
    known = set()

    @callback
    def update():
        actions = _available_actions(coordinator)
        new = [op for op in FLUX_OPERATIONS if op in actions and op not in known]
        if new:
            known.update(new)
            async_add_entities([FluxButton(coordinator, op) for op in new])

    entry.async_on_unload(coordinator.async_add_listener(update))
    update()


class FluxButton(WhatEntity, ButtonEntity):
    def __init__(self, coordinator, operation):
        super().__init__(coordinator, f"flux_{operation}", operation)
        self.operation = operation

    @property
    def available(self):
        return self.operation in _available_actions(self.coordinator)

    @callback
    def _handle_coordinator_update(self):
        available = self.available
        if available != getattr(self, "_previous_available", None):
            self._previous_available = available
            self.async_write_ha_state()

    async def async_press(self):
        if not self.available:
            raise HomeAssistantError(translation_domain="what", translation_key="flux_control_unavailable")
        try:
            await self.coordinator.client.command("flux", {"operation": self.operation})
        except (ConnectionError, OSError, TimeoutError, aiohttp.ClientError) as err:
            raise HomeAssistantError(str(err) or "f.lux command outcome unknown. It was not retried.") from err
