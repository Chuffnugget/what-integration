"""Exercise the read-only Recorder preview with HA's registries and YAML schema."""
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import voluptuous as vol
import yaml
from homeassistant.components import recorder
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Context, SupportsResponse
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import entity_registry as er

from custom_components.what.recorder_service import register_recorder_service

pytestmark = pytest.mark.asyncio


async def preview(hass, sensors, **kwargs):
    return await hass.services.async_call(
        "what", "recorder_exclusions", {"sensors": sensors}, blocking=True, return_response=True, **kwargs,
    )


async def test_current_ids_across_offline_pcs(flow_hass, paired_entry):
    hass = flow_hass
    register_recorder_service(hass)
    assert hass.services.supports_response("what", "recorder_exclusions") is SupportsResponse.ONLY
    second = ConfigEntry(
        domain="what", title="Second PC", unique_id="pc-two", version=1, minor_version=1,
        data={}, options={}, source="user", discovery_keys=MappingProxyType({}), subentries_data=[],
    )
    await hass.config_entries.async_add(second)
    registry = er.async_get(hass)
    first = registry.async_get_or_create("sensor", "what", "cpu_load", config_entry=paired_entry)
    other = registry.async_get_or_create("binary_sensor", "what", "busy", config_entry=second)
    registry.async_get_or_create("sensor", "what", "unselected", config_entry=second)
    renamed = registry.async_update_entity(first.entity_id, new_entity_id="sensor.my_renamed_cpu")
    result = await preview(hass, [first.id, other.entity_id, renamed.entity_id])
    expected = sorted([renamed.entity_id, other.entity_id])
    assert result == {"recorder": {"exclude": {"entities": expected}}}
    parsed = yaml.safe_load(yaml.safe_dump(result))
    assert recorder.CONFIG_SCHEMA(parsed)["recorder"]["exclude"]["entities"] == expected
    assert await preview(hass, renamed.entity_id) == {"recorder": {"exclude": {"entities": [renamed.entity_id]}}}
    assert registry.async_get(renamed.entity_id) is renamed


async def test_reject_invalid_or_mixed_selection(flow_hass, paired_entry):
    hass = flow_hass
    register_recorder_service(hass)
    registry = er.async_get(hass)
    selected = registry.async_get_or_create("sensor", "what", "core", config_entry=paired_entry)
    button = registry.async_get_or_create("button", "what", "power", config_entry=paired_entry)
    foreign = registry.async_get_or_create("sensor", "other", "what_pc_core")
    for invalid in [button.entity_id, foreign.entity_id, "sensor.unknown"]:
        with pytest.raises(ServiceValidationError) as error:
            await preview(hass, [selected.entity_id, invalid])
        assert error.value.translation_key == "invalid_recorder_sensor"
    for invalid in [[], ["sensor.*"], ["all"]]:
        with pytest.raises(vol.Invalid):
            await preview(hass, invalid)


async def test_recorder_preview_requires_administrator(flow_hass, paired_entry):
    hass = flow_hass
    register_recorder_service(hass)
    entry = er.async_get(hass).async_get_or_create("sensor", "what", "cpu", config_entry=paired_entry)
    auth = SimpleNamespace(async_get_user=AsyncMock(return_value=SimpleNamespace(is_admin=False)))
    with patch.object(hass, "auth", auth, create=True):
        with pytest.raises(Unauthorized):
            await preview(hass, entry.entity_id, context=Context(user_id="viewer"))
