"""Album art for the current Windows media session."""
import hashlib

from homeassistant.components.image import ImageEntity
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from .const import ALBUM_ART_ID, ALBUM_ART_SIGNAL, ReadingContext
from .entity import WhatEntity
from .protocol import album_art_bytes

PARALLEL_UPDATES = 0


def _art_value(coordinator):
    row = coordinator.readings.get(ALBUM_ART_ID)
    if (coordinator.last_update_success and row and row.get("source") == "windows"
            and row.get("kind") == "image" and row.get("available")):
        return row.get("value")
    return None


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = entry.runtime_data
    added = False

    @callback
    def add_album_art():
        nonlocal added
        if not added and _art_value(coordinator):
            entity = WindowsAlbumArt(coordinator)
            if entity.available:
                added = True
                async_add_entities([entity])

    # A session without a thumbnail still publishes a null reading. Wait for
    # the first actual cover, including a later delta for an already known ID.
    entry.async_on_unload(coordinator.async_add_listener(
        add_album_art, ReadingContext(ALBUM_ART_ID)
    ))
    add_album_art()


class WindowsAlbumArt(WhatEntity, ImageEntity):
    """Serve only this PC's current shared cover through HA's image proxy."""

    _attr_content_type = "image/jpeg"

    def __init__(self, coordinator):
        row = coordinator.readings.get(ALBUM_ART_ID) or {}
        label = f"{row.get('group', 'Media')} {row.get('name', 'Album art')}".strip()
        super().__init__(coordinator, ALBUM_ART_ID, label)
        # CoordinatorEntity does not initialise ImageEntity's proxy tokens.
        ImageEntity.__init__(self, coordinator.hass)
        self.identifier = ALBUM_ART_ID
        self.coordinator_context = ReadingContext(ALBUM_ART_ID)
        self._last_value = self._jpeg = self._version = None
        self._refresh_cover()

    def _refresh_cover(self):
        value = _art_value(self.coordinator)
        if value == self._last_value:
            return
        self._last_value = value
        self._jpeg = album_art_bytes(self.coordinator.readings.get(ALBUM_ART_ID)) if value else None
        self._version = hashlib.sha256(value.encode()).hexdigest()[:12] if self._jpeg else None
        self._attr_image_last_updated = dt_util.utcnow() if self._jpeg else None

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self._refresh_cover()
        self.coordinator.album_art_entity_id = self.entity_id
        # Follow HA's own URL, including token rotation and entity renames.
        self.async_on_remove(async_track_state_change_event(
            self.hass, self.entity_id, self._image_state_changed
        ))

    async def async_will_remove_from_hass(self):
        if self.coordinator.album_art_entity_id == self.entity_id:
            self.coordinator.album_art_entity_id = None
            self._publish_picture(None)
        await super().async_will_remove_from_hass()

    @callback
    def _image_state_changed(self, event):
        if self.coordinator.album_art_entity_id != self.entity_id:
            return
        state = self.hass.states.get(self.entity_id)
        url = state.attributes.get("entity_picture") if state and self.available else None
        self._publish_picture(f"{url}&v={self._version}" if url else None)

    def _publish_picture(self, picture):
        if self.coordinator.album_art_picture != picture:
            self.coordinator.album_art_picture = picture
            async_dispatcher_send(
                self.hass, ALBUM_ART_SIGNAL.format(self.coordinator.entry.entry_id)
            )

    @property
    def available(self):
        return bool(super().available and self._jpeg
                    and self._last_value == _art_value(self.coordinator))

    @callback
    def _handle_coordinator_update(self):
        self._refresh_cover()
        super()._handle_coordinator_update()

    async def async_image(self):
        """The proxy can still be requested while the PC is disconnected."""
        return self._jpeg if self.available else None
