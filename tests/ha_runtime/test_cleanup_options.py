"""Exercise entity cleanup through HA's options manager and entity registry."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
import voluptuous as vol
from homeassistant.helpers import entity_registry as er

from conftest import HELLO

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def cleanup(flow_hass, paired_entry):
    from custom_components.what.coordinator import WhatCoordinator

    with patch("custom_components.what.coordinator.async_get_clientsession", return_value=None):
        coordinator = WhatCoordinator(flow_hass, paired_entry)
    paired_entry.runtime_data = coordinator
    coordinator.hello = HELLO
    coordinator._accept({"sensors": [], "selected_sensor_ids": ["keep"]})
    registry = er.async_get(flow_hass)

    def add(key, *, disabled=False, domain="sensor"):
        return registry.async_get_or_create(
            domain, "what", f"{paired_entry.unique_id}_{key}", suggested_object_id=key,
            config_entry=paired_entry, disabled_by=er.RegistryEntryDisabler.USER if disabled else None,
        ).entity_id

    with patch.object(flow_hass.config_entries, "async_reload", AsyncMock(return_value=True)) as reload_entry:
        try:
            yield SimpleNamespace(flows=flow_hass.config_entries.options, entry=paired_entry,
                                  coordinator=coordinator, add=add, get=registry.async_get, reload=reload_entry)
        finally:
            coordinator.entity_maintenance.stop()


async def _preview(cleanup, *, disabled=False):
    menu = await cleanup.flows.async_init(cleanup.entry.entry_id)
    assert "cleanup" in menu["menu_options"]
    form = await cleanup.flows.async_configure(menu["flow_id"], {"next_step_id": "cleanup"})
    assert form["step_id"] == "cleanup"
    assert form["data_schema"]({}) == {"disabled_only": False}
    return await cleanup.flows.async_configure(form["flow_id"], {"disabled_only": disabled})


async def _confirm_form(cleanup, review):
    form = await cleanup.flows.async_configure(review["flow_id"], {"action": "confirm"})
    assert form["step_id"] == "cleanup_confirm"
    schema = form["data_schema"]
    with pytest.raises(vol.Invalid):
        schema({})
    token, = (row["value"] for row in schema.schema["approval"].config["options"] if row["value"] != "cancel")
    assert token not in repr(cleanup.coordinator.entity_maintenance.state)
    return form, token


async def test_full_review_page_jump_and_explicit_confirmation(cleanup):
    options = dict(cleanup.entry.options)
    enabled = sorted(cleanup.add(f"old_{i:03d}") for i in range(101))
    keep = cleanup.add("keep")
    disabled = cleanup.add("disabled", disabled=True)
    review = await _preview(cleanup)
    assert review["step_id"] == "cleanup_review"
    details = review["description_placeholders"]
    assert details["pc"] == cleanup.entry.title
    assert (details["count"], details["enabled"], details["disabled"]) == ("101", "101", "0")
    assert details["pages"] == "3" and details["entities"].splitlines() == enabled[:50]
    for page in (3, 2):
        review = await cleanup.flows.async_configure(review["flow_id"], {"action": "show_page", "page": page})
        details = review["description_placeholders"]
        assert details["page"] == str(page)
        assert details["entities"].splitlines() == enabled[(page - 1) * 50:page * 50]
    form, token = await _confirm_form(cleanup, review)
    assert form["description_placeholders"]["count"] == "101"
    assert all(cleanup.get(name) for name in enabled)
    cleanup.reload.assert_not_awaited()
    result = await cleanup.flows.async_configure(form["flow_id"], {"approval": token})
    assert result["reason"] == "cleanup_removed"
    assert result["description_placeholders"]["count"] == "101"
    assert not any(cleanup.get(name) for name in enabled)
    assert cleanup.get(disabled) and cleanup.get(keep)
    cleanup.reload.assert_awaited_once_with(cleanup.entry.entry_id)
    assert cleanup.entry.options == options


async def test_cleanup_yields_to_ha_and_reports_interrupted_count(cleanup):
    names = sorted(cleanup.add(f"batch_{i:03d}") for i in range(130))
    review = await _preview(cleanup)
    form, token = await _confirm_form(cleanup, review)
    task = asyncio.create_task(cleanup.flows.async_configure(form["flow_id"], {"approval": token}))
    # Observe real registry mutations from a separate callback. A synchronous
    # delete loop would already have removed every entry before we could run.
    async with asyncio.timeout(5):
        while cleanup.get(names[0]) and not task.done():
            await asyncio.sleep(0)
        count = sum(cleanup.get(name) is None for name in names)
        cleanup.coordinator.entity_maintenance.disconnect()
        result = await task
    assert 0 < count < len(names)
    assert result["reason"] == "cleanup_interrupted"
    assert result["description_placeholders"]["count"] == str(count)
    assert all(cleanup.get(name) for name in names[count:])
    cleanup.reload.assert_awaited_once_with(cleanup.entry.entry_id)


async def test_upgraded_entry_can_review_only_the_retired_button(cleanup):
    old = cleanup.add("entity_cleanup_remove", domain="button")
    current = cleanup.add("entity_cleanup_preview", domain="button")
    other = cleanup.add("entity_cleanup_remove_other", domain="button")
    review = await _preview(cleanup)
    assert review["description_placeholders"]["entities"] == old
    form, token = await _confirm_form(cleanup, review)
    assert cleanup.get(old)
    result = await cleanup.flows.async_configure(form["flow_id"], {"approval": token})
    assert result["reason"] == "cleanup_removed"
    assert not cleanup.get(old) and cleanup.get(current) and cleanup.get(other)


async def test_cleanup_rechecks_album_art_sharing_before_removal(cleanup):
    key = "win_media_album_art"
    art = cleanup.add(key, domain="image")
    other = cleanup.add("another_image", domain="image")
    review = await _preview(cleanup)
    assert review["description_placeholders"]["entities"] == art
    form, token = await _confirm_form(cleanup, review)
    cleanup.coordinator._accept({"sensors": [], "selected_sensor_ids": ["keep", key]})
    result = await cleanup.flows.async_configure(form["flow_id"], {"approval": token})
    assert result["description_placeholders"]["count"] == "0"
    assert cleanup.get(art) and cleanup.get(other)
    cleanup.coordinator._accept({"sensors": [], "selected_sensor_ids": ["keep"]})
    form, token = await _confirm_form(cleanup, await _preview(cleanup))
    result = await cleanup.flows.async_configure(form["flow_id"], {"approval": token})
    assert result["description_placeholders"]["count"] == "1"
    assert not cleanup.get(art) and cleanup.get(other)


async def test_disabled_entities_require_a_separate_review(cleanup):
    disabled = cleanup.add("disabled", disabled=True)
    assert (await _preview(cleanup))["reason"] == "cleanup_empty"
    enabled = cleanup.add("enabled")
    review = await _preview(cleanup, disabled=True)
    details = review["description_placeholders"]
    assert (details["enabled"], details["disabled"], details["entities"]) == ("0", "1", disabled)
    assert "page" not in review["data_schema"].schema
    form, token = await _confirm_form(cleanup, review)
    result = await cleanup.flows.async_configure(form["flow_id"], {"approval": token})
    assert result["reason"] == "cleanup_removed"
    assert cleanup.get(disabled) is None and cleanup.get(enabled)


async def test_an_older_tab_cannot_approve_or_cancel_another_review(cleanup):
    first = cleanup.add("first")
    old_form, old_token = await _confirm_form(cleanup, await _preview(cleanup))
    cleanup.coordinator._accept({"sensors": [], "selected_sensor_ids": ["keep", "first"]})
    second = cleanup.add("second")
    new_form, new_token = await _confirm_form(cleanup, await _preview(cleanup))
    assert old_token != new_token
    with pytest.raises(vol.Invalid):
        old_form["data_schema"]({"approval": new_token})
    refused = await cleanup.flows.async_configure(old_form["flow_id"], {"approval": old_token})
    assert refused["reason"] == "cleanup_invalid"
    assert cleanup.get(first) and cleanup.get(second)
    cleanup.reload.assert_not_awaited()
    result = await cleanup.flows.async_configure(new_form["flow_id"], {"approval": new_token})
    assert result["reason"] == "cleanup_removed"
    assert cleanup.get(first) and cleanup.get(second) is None


@pytest.mark.parametrize("change", ["cancel", "disconnect", "reload"])
async def test_cancel_and_route_changes_never_remove_entities(cleanup, change):
    old = cleanup.add("old")
    form, token = await _confirm_form(cleanup, await _preview(cleanup))
    if change == "reload":
        cleanup.entry.runtime_data = SimpleNamespace(entity_maintenance=AsyncMock())
    elif change == "disconnect":
        cleanup.coordinator.entity_maintenance.disconnect()
    result = await cleanup.flows.async_configure(
        form["flow_id"], {"approval": "cancel" if change == "cancel" else token},
    )
    assert result["reason"] == ("cleanup_cancelled" if change == "cancel" else "cleanup_invalid")
    assert cleanup.get(old)
    cleanup.reload.assert_not_awaited()


async def test_cleanup_needs_a_loaded_pc(flow_hass, paired_entry):
    flows = flow_hass.config_entries.options
    menu = await flows.async_init(paired_entry.entry_id)
    result = await flows.async_configure(menu["flow_id"], {"next_step_id": "cleanup"})
    assert result["reason"] == "cleanup_unavailable"
