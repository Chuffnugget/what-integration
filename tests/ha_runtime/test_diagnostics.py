"""Recovery notices and exported diagnostics must remain useful and private."""
import json
from types import SimpleNamespace
import time
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from homeassistant.helpers import issue_registry as ir

from conftest import HELLO, PAIRING

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("alternate_enabled", [False, True])
async def test_certificate_failure_creates_repair_without_blocking_alternates(
    flow_hass, paired_entry, alternate_enabled,
):
    from homeassistant.exceptions import ConfigEntryNotReady
    from custom_components.what.coordinator import WhatCoordinator

    flow_hass.config_entries.async_update_entry(
        paired_entry, options={"remote_enabled": alternate_enabled},
    )
    with patch("custom_components.what.coordinator.async_get_clientsession", return_value=None):
        coordinator = WhatCoordinator(flow_hass, paired_entry)
    coordinator.client.connect = AsyncMock(side_effect=aiohttp.ServerFingerprintMismatch(
        b"old", b"new", "private-host", 1234,
    ))
    if alternate_enabled:
        await coordinator.async_connect()
        assert coordinator.hello["device_id"] == paired_entry.unique_id
        assert not coordinator.last_update_success
    else:
        with pytest.raises(ConfigEntryNotReady):
            await coordinator.async_connect(restore_offline=True)
        assert coordinator.data is None
    assert ir.async_get(flow_hass).async_get_issue(
        "what", f"{paired_entry.entry_id}_local_certificate_mismatch",
    )


async def test_repairs_are_route_specific_and_bounded(flow_hass, paired_entry):
    from custom_components.what import async_remove_entry
    from custom_components.what.connection_health import ConnectionHealth
    from custom_components.what.protocol import IncompatibleProtocolError

    health = ConnectionHealth(flow_hass, paired_entry)
    registry = ir.async_get(flow_hass)
    local_issue = f"{paired_entry.entry_id}_local_certificate_mismatch"
    health.failed("local", aiohttp.ServerFingerprintMismatch(b"old", b"new", "private-host", 1234))
    assert registry.async_get_issue("what", local_issue) is not None
    health.recovered("mqtt")
    assert registry.async_get_issue("what", local_issue) is not None
    health.recovered("local")
    assert registry.async_get_issue("what", local_issue) is None

    for _ in range(30):
        health.failed("remote", TimeoutError("private-error"))
    assert health.failures[-1]["count"] == 30
    assert not registry.issues
    for _ in range(15):
        health.failed("mqtt", IncompatibleProtocolError("private-protocol-error"))
        health.failed("local", ConnectionError("private-host"))
    assert len(health.failures) == 12
    assert "private" not in json.dumps(health.diagnostics())
    assert registry.async_get_issue("what", f"{paired_entry.entry_id}_mqtt_protocol_mismatch")
    await async_remove_entry(flow_hass, paired_entry)
    assert not registry.issues


async def test_diagnostics_before_setup(flow_hass, paired_entry):
    from custom_components.what.diagnostics import async_get_config_entry_diagnostics

    report = await async_get_config_entry_diagnostics(flow_hass, paired_entry)
    assert report["snapshot_available"] is False
    assert report["connected"] is False
    assert report["integration_version"]
    assert report["home_assistant_version"]
    assert PAIRING["token"] not in json.dumps(report)
    assert report["routes_enabled"]["direct_enabled"] is True


async def test_diagnostics_only_include_effective_desktop_access(flow_hass, paired_entry):
    from custom_components.what.desktop_catalog import DASHBOARD_IMPORT, DESKTOP_ACCESS, VIEW, VIEW_ALL
    from custom_components.what.diagnostics import async_get_config_entry_diagnostics

    entry = SimpleNamespace(
        state=paired_entry.state,
        options={"direct_enabled": False, "mqtt_enabled": True, "remote_enabled": False,
                 DESKTOP_ACCESS: "view", VIEW_ALL: False, VIEW: ["camera.private_fixture"]},
    )
    report = await async_get_config_entry_diagnostics(flow_hass, entry)
    assert report["routes_enabled"] == {"direct_enabled": False, "mqtt_enabled": True, "remote_enabled": False}
    assert report["desktop"] == {"access": "view", "view_all": False, "dashboard_import": False}
    assert "private_fixture" not in json.dumps(report)
    entry.options[DASHBOARD_IMPORT] = True
    assert not (await async_get_config_entry_diagnostics(flow_hass, entry))["desktop"]["dashboard_import"]
    entry.options[VIEW_ALL] = True
    assert (await async_get_config_entry_diagnostics(flow_hass, entry))["desktop"]["dashboard_import"]


async def test_diagnostics_distinguish_waiting_from_a_cached_snapshot(flow_hass, paired_entry):
    from custom_components.what.coordinator import WhatCoordinator, UpdateFailed
    from custom_components.what.diagnostics import async_get_config_entry_diagnostics

    with patch("custom_components.what.coordinator.async_get_clientsession", return_value=None):
        coordinator = WhatCoordinator(flow_hass, paired_entry)
    paired_entry.runtime_data = coordinator
    coordinator._wait_for_authenticated_connection()
    report = await async_get_config_entry_diagnostics(flow_hass, paired_entry)
    assert not report["snapshot_available"] and report["snapshot_age_seconds"] is None
    coordinator._accept({"sensors": []})
    for connected in (True, False):
        if not connected:
            coordinator.async_set_update_error(UpdateFailed("Disconnected"))
        report = await async_get_config_entry_diagnostics(flow_hass, paired_entry)
        assert report["connected"] is connected
        assert report["snapshot_available"] and report["snapshot_age_seconds"] >= 0


async def test_diagnostics_include_modules_without_private_payloads(flow_hass, paired_entry):
    from custom_components.what.connection_health import ConnectionHealth
    from custom_components.what.diagnostics import async_get_config_entry_diagnostics, MODULES

    secret = "PRIVATE-DIAGNOSTIC-FIXTURE"
    health = ConnectionHealth(flow_hass, paired_entry)
    health.failed("local", ConnectionError(secret))
    coordinator = SimpleNamespace(
        entry=paired_entry, health=health, last_update_success=True, transport="mqtt",
        last_snapshot_received=time.monotonic(), hello=dict(HELLO),
        reading_counts={"published_entities": 2, "unavailable_readings": 1, "beacn_unavailable_controls": 0},
        readings={
            "a": {"source": "hwinfo", "value": secret, "available": True, "name": secret},
            "b": {"source": "custom", "value": None, "available": False, "name": secret},
        },
        data={
            "healthy": True, "hwinfo_enabled": True,
            "beacn": {"enabled": True, "connected": True, "app_version": "1.2.3", "serial": secret},
            "icue": {"sdk_version": secret, "status": secret, "devices": [{"name": secret}]},
            "custom": {"cloud": False, "actions": [{"command": secret}]},
            "wallpaper": {"current_wallpaper": secret},
            "controls": {"permissions": {"media": True, "urls": False, secret: True},
                         "announcements_enabled": True, "shell_enabled": False},
            "app": {"cpu_percent": 1.0, "memory_bytes": 1000, "release_url": secret},
            "notifications": {"events": [{"reply": secret}]},
        },
    )
    paired_entry.runtime_data = coordinator
    report = await async_get_config_entry_diagnostics(flow_hass, paired_entry)
    encoded = json.dumps(report)
    for private in (secret, PAIRING["host"], PAIRING["token"], PAIRING["fingerprint"]):
        assert private not in encoded
    assert report["connection"]["connection_transport"] == "MQTT"
    assert set(report["modules"]) == set(MODULES)
    assert report["modules"]["hwinfo"]["readings"] == 1
    assert report["modules"]["custom"]["unavailable_readings"] == 1
    assert report["modules"]["beacn"]["versions"]["app_version"] == "1.2.3"
    assert report["modules"]["icue"]["versions"]["sdk_version"] is None
    assert report["modules"]["icue"]["devices_count"] == 1
    assert report["windows_permissions"] == {"media": True, "urls": False}
    assert report["extra_permissions"] == {"announcements_enabled": True, "shell_enabled": False}
    assert report["app_version"] == HELLO["app_version"]


async def test_diagnostics_skip_untyped_fields_and_private_version_labels(flow_hass, paired_entry):
    from custom_components.what.connection_health import ConnectionHealth
    from custom_components.what.diagnostics import async_get_config_entry_diagnostics

    secret = "PrivateFixture"
    coordinator = SimpleNamespace(
        entry=paired_entry, health=ConnectionHealth(flow_hass, paired_entry),
        last_update_success=False, transport="local", last_snapshot_received=None,
        hello={"app_version": "1.2.3+" + secret},
        reading_counts={"published_entities": 0, "extra": secret}, readings={},
        data={"license": secret, "sample_age": secret, "publish_seconds": [secret],
              "beacn": {"app_version": "1.2.3-" + secret, "driver_version": "2.0.6.102"},
              "app": {"logging": secret, "publishing_interval_ms": secret, "memory_bytes": 1024}},
    )
    paired_entry.runtime_data = coordinator
    report = await async_get_config_entry_diagnostics(flow_hass, paired_entry)
    assert secret not in json.dumps(report)
    assert report["app"] == {"memory_bytes": 1024}
    assert report["modules"]["beacn"]["versions"]["driver_version"] == "2.0.6.102"


async def test_renamed_hwinfo_headroom_switches_to_delta_after_first_live_sample(flow_hass, paired_entry):
    from homeassistant.components.sensor.const import UNIT_CONVERTERS
    from custom_components.what.coordinator import WhatCoordinator
    from custom_components.what.sensor import HardwareSensor

    with patch.object(WhatCoordinator, "_new_client", return_value=None):
        coordinator = WhatCoordinator(flow_hass, paired_entry)
    coordinator.hello = HELLO
    row = {"source": "hwinfo", "name": "Thermal margin", "group": "CPU", "unit": "°C",
           "kind": "number", "value": 20, "available": True, "state_class": "measurement"}
    coordinator.readings = {"hw": row}
    entity = HardwareSensor(coordinator, "hw", row)
    row["temperature_delta"] = True
    assert UNIT_CONVERTERS[entity.device_class].convert(entity.native_value, entity.native_unit_of_measurement, "°F") == 36
