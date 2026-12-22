"""Binary sensors: Windows on/off readings plus connection and data-problem diagnostics."""
from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.const import EntityCategory

from .const import ReadingContext
from .entity import WhatEntity
from .reading_platform import setup_readings

# Readings arrive through the coordinator.
PARALLEL_UPDATES = 0


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = entry.runtime_data
    setup_readings(entry, async_add_entities, WindowsBinarySensor, binary=True)
    async_add_entities(
        [ConnectionSensor(coordinator), SourceSensor(coordinator), WindowsSourceSensor(coordinator)],
    )


class ConnectionSensor(WhatEntity, BinarySensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_available = True

    def __init__(self, coordinator):
        super().__init__(coordinator, "connection", "PC connection")

    @property
    def available(self):
        return True

    @property
    def is_on(self):
        return self.coordinator.last_update_success


class SourceSensor(WhatEntity, BinarySensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator):
        super().__init__(coordinator, "source_problem", "HWiNFO data problem")

    @property
    def is_on(self):
        return self.coordinator.data["hwinfo_enabled"] and not self.coordinator.data["healthy"]


class WindowsBinarySensor(WhatEntity, BinarySensorEntity):
    def __init__(self, coordinator, identifier, row):
        super().__init__(coordinator, identifier, f"{row['group']} {row['name']}")
        self.identifier = identifier
        self.coordinator_context = ReadingContext(identifier)
        if identifier in {"obs_connected", "network_link", "network_internet", "network_ipv4",
                          "network_ipv6", "network_reachable"}:
            self._attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
        elif identifier in {"obs_record_active", "obs_stream_active", "obs_replay_buffer", "obs_virtual_camera"}:
            self._attr_device_class = BinarySensorDeviceClass.RUNNING
        elif identifier == "win_opt_windows_updates_reboot":
            self._attr_device_class = BinarySensorDeviceClass.PROBLEM
        # No lock device class: Windows' value is True when locked, the inverse
        # of HA's lock binary_sensor semantics. Preserve the plain boolean.

    @property
    def available(self):
        row = self.coordinator.readings.get(self.identifier)
        return bool(super().available and row and row["available"] and row["kind"] == "binary")

    @property
    def is_on(self):
        row = self.coordinator.readings.get(self.identifier)
        return row["value"] if row else None


class WindowsSourceSensor(WhatEntity, BinarySensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator):
        super().__init__(coordinator, "windows_problem", "Windows collection problem")

    @property
    def is_on(self):
        return not self.coordinator.data["windows_healthy"]
