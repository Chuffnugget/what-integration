"""Preview Recorder exclusions for selected WHAT sensors without changing HA."""
import voluptuous as vol
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv, entity_registry as er

from .const import DOMAIN
from .service_target import require_admin

SCHEMA = vol.Schema({
    vol.Required("sensors"): vol.All(cv.ensure_list, [cv.entity_id_or_uuid], vol.Length(min=1)),
})


def register_recorder_service(hass):
    async def recorder_exclusions(call):
        await require_admin(hass, call)
        registry = er.async_get(hass)
        selected = set()
        for identifier in call.data["sensors"]:
            # Registry IDs survive renames. Recorder requires the current entity ID.
            entry = registry.async_get(identifier)
            if (entry is None or entry.platform != DOMAIN or not entry.config_entry_id
                    or entry.domain not in {"sensor", "binary_sensor"}):
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="invalid_recorder_sensor",
                    translation_placeholders={"sensor": identifier},
                )
            selected.add(entry.entity_id)

        # Developer Tools renders the response as copyable YAML.
        return {"recorder": {"exclude": {"entities": sorted(selected)}}}

    hass.services.async_register(
        DOMAIN, "recorder_exclusions", recorder_exclusions,
        schema=SCHEMA, supports_response=SupportsResponse.ONLY,
    )
