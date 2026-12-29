"""Config entry diagnostics. Only listed fields are included, so addresses, tokens and readings stay out."""
import math
import re
import time

from homeassistant.const import __version__ as HA_VERSION
from homeassistant.loader import async_get_integration

from .connection_info import CONNECTION_SENSORS, connection_info
from .const import DOMAIN, PROTOCOL_VERSION
from .desktop_catalog import access_mode, view_all
from .desktop_dashboards import allowed as dashboard_import_allowed

MODULES = ("what", "windows", "hwinfo", "obs", "network", "coretemp", "nvidia", "beacn", "voicemeeter", "icue",
           "icue_automation", "wallpaper", "flux", "custom", "dynamic_lighting", "displays")
FLAGS = ("enabled", "connected", "ready", "healthy", "running", "installed", "available",
         "extended_enabled", "control_enabled", "cloud", "busy", "reconnect_pending")
VERSION_FIELDS = ("app_version", "sdk_version", "driver_version", "installed_version")


def safe_version(value):
    if isinstance(value, str) and re.fullmatch(
        r"[0-9]{1,5}(?:\.[0-9]{1,5}){0,3}(?:-(?:alpha|beta|rc|dev)\.?[0-9]{0,5})?(?:\+[0-9]{1,5})?", value
    ):
        return value
    return None


def safe_number(value):
    """Omit labels, unexpected objects and non-finite values from exported metrics."""
    if type(value) in (int, float) and -(2**53) <= value <= 2**53 and math.isfinite(value):
        return value
    return None


def module_diagnostics(data, readings):
    result = {}
    for name in MODULES:
        state = data.get(name, {})
        if not isinstance(state, dict):
            state = {}
        result[name] = {
            "reported": name in data,
            "readings": 0,
            "unavailable_readings": 0,
            "flags": {key: state[key] for key in FLAGS if type(state.get(key)) is bool},
            "versions": {key: safe_version(state.get(key)) for key in VERSION_FIELDS},
        }
        for key in ("controls", "devices", "actions", "monitors"):
            if isinstance(state.get(key), list):
                result[name][key + "_count"] = len(state[key])
    for row in readings.values():
        source = result.get(row.get("source"))
        if source is not None:
            source["reported"] = True
            source["readings"] += 1
            source["unavailable_readings"] += int(not row.get("available") or row.get("value") is None)
    for source, wire_keys in {
        "hwinfo": {"enabled": "hwinfo_enabled", "healthy": "healthy"},
        "windows": {"healthy": "windows_healthy"},
    }.items():
        for flag, key in wire_keys.items():
            if type(data.get(key)) is bool:
                result[source]["reported"] = True
                result[source]["flags"][flag] = data[key]
    return result


async def async_get_config_entry_diagnostics(hass, entry):
    integration = await async_get_integration(hass, DOMAIN)
    report = {
        "integration_version": integration.version,
        "home_assistant_version": HA_VERSION,
        "entry_state": entry.state.value,
        "protocol": PROTOCOL_VERSION,
        "routes_enabled": {
            "direct_enabled": entry.options.get("direct_enabled", True) is True,
            "remote_enabled": entry.options.get("remote_enabled") is True,
            "mqtt_enabled": entry.options.get("mqtt_enabled") is True,
        },
        "desktop": {
            "access": access_mode(entry.options),
            "view_all": view_all(entry.options),
            "dashboard_import": dashboard_import_allowed(entry.options),
        },
    }
    coordinator = getattr(entry, "runtime_data", None)
    if coordinator is None:
        return report | {"connected": False, "snapshot_available": False}
    data = coordinator.data or {}
    controls = data.get("controls", {})
    app = data.get("app", {})
    app_metrics = {key: app[key] for key in ("control_enabled", "logging", "restart_available")
                   if type(app.get(key)) is bool}
    for key in ("publishing_interval_ms", "high_interval_ms", "uptime_seconds", "cpu_percent", "memory_bytes"):
        value = safe_number(app.get(key))
        if value is not None:
            app_metrics[key] = value
    last_seen = getattr(coordinator, "last_snapshot_received", None)
    report.update({
        "connected": coordinator.last_update_success,
        "snapshot_available": last_seen is not None,
        "snapshot_age_seconds": max(0, round(time.monotonic() - last_seen, 1)) if last_seen is not None else None,
        "source_sample_age": safe_number(data.get("sample_age")),
        "publish_seconds": safe_number(data.get("publish_seconds")),
        "self_reported_edition": data.get("license") if data.get("license") in ("free", "pro", "unknown") else None,
        "connection": {key: value for key, value in connection_info(coordinator).items()
                       if key in CONNECTION_SENSORS or key == "endpoint_scope"},
        "connection_health": coordinator.health.diagnostics(),
        "app_version": safe_version(coordinator.hello.get("app_version")),
        "modules": module_diagnostics(data, coordinator.readings),
        "windows_permissions": {key: value for key, value in controls.get("permissions", {}).items()
                                if key in {"media", "power", "power_plan", "urls", "monitor"}
                                and type(value) is bool},
        "extra_permissions": {key: controls[key] for key in
                              ("notifications_enabled", "announcements_enabled", "input_enabled", "shell_enabled")
                              if type(controls.get(key)) is bool},
        "app": app_metrics,
    })
    return report
