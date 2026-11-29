"""Resolve the WHAT PC a service call is aimed at."""
from .const import DOMAIN


async def require_admin(hass, call):
    """Plain PC services require an administrator; internal automations have no user."""
    from homeassistant.exceptions import Unauthorized

    if call.context.user_id:
        user = await hass.auth.async_get_user(call.context.user_id)
        if user is None or not user.is_admin:
            raise Unauthorized()


def coordinator_for_device(hass, device_id):
    """Return the loaded coordinator for a device picked in a service call.

    Imports happen here rather than at module level so the service modules can be
    reloaded independently in tests.
    """
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import device_registry as dr

    registry = dr.async_get(hass)
    # Older automations can target a device id HA has since split between integrations.
    devices = registry.async_get_devices_for_composite_device_id(device_id)
    if not devices:
        device = registry.async_get(device_id)
        if device is None:
            raise HomeAssistantError(
                "Choose a WHAT PC",
                translation_domain=DOMAIN,
                translation_key="choose_a_what_pc",
            )
        devices = [device]
    entry_ids = {device.config_entry_id for device in devices}
    entries = (hass.config_entries.async_get_entry(identifier) for identifier in entry_ids)
    coordinators = [entry.runtime_data for entry in entries if entry is not None and entry.domain == DOMAIN
                    and getattr(entry, "runtime_data", None) is not None]
    if len(coordinators) != 1:
        raise HomeAssistantError(
            "The selected PC is not loaded or is ambiguous",
            translation_domain=DOMAIN,
            translation_key="the_selected_pc_is_not_loaded_or_is_ambiguous",
        )
    return coordinators[0]
