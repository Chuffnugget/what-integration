"""Album art for the current Windows media session."""
import base64

from homeassistant.components.image import ImageEntity
from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from .entity import WhatEntity

# The coordinator pushes the reading; the image itself is served on demand.
PARALLEL_UPDATES = 0

IDENTIFIER = "win_media_album_art"


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = entry.runtime_data
    added = False

    @callback
    def add_album_art():
        # Create the entity only once the PC actually sends the reading: PCs
        # with media_titles disabled (or older apps) never send it, and an
        # entity that is permanently unavailable can never be reaped
        # automatically (entity_cleanup only covers sensor/number/switch).
        # Mirrors the dynamic discovery pattern in sensor.py.
        nonlocal added
        if not added and IDENTIFIER in coordinator.readings:
            added = True
            async_add_entities([WindowsAlbumArt(coordinator)])

    entry.async_on_unload(coordinator.async_add_listener(add_album_art))
    add_album_art()


class WindowsAlbumArt(WhatEntity, ImageEntity):
    """Serves the PC's Base64 album-art reading as a Home Assistant image.

    The reading is gated by the PC's media_titles privacy setting, so this
    entity only appears while that option is enabled on the PC.
    """

    _attr_content_type = "image/jpeg"

    def __init__(self, coordinator):
        # sensor.py names sensor entities "<group> <name>" ("Media Artist", ...);
        # mirror that composition so this image entity reads consistently
        # beside the other media sensors instead of a bare "Album art".
        row = coordinator.readings.get(IDENTIFIER) or {}
        label = f"{row.get('group', 'Media')} {row.get('name', 'Album art')}".strip()
        super().__init__(coordinator, IDENTIFIER, label)
        # The MRO is WhatEntity -> CoordinatorEntity -> ImageEntity -> Entity,
        # and CoordinatorEntity.__init__ does not call super().__init__(), so
        # ImageEntity's initialization would otherwise be skipped entirely.
        # This explicit call is load-bearing: if HA ever adds that super()
        # call, this becomes a duplicate initialization.
        ImageEntity.__init__(self, coordinator.hass)
        self._last_value = None

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        # The media player points entity_picture at this entity's
        # /api/image_proxy URL; record the id once HA has assigned one.
        self.coordinator.album_art_entity_id = self.entity_id

    @property
    def available(self):
        row = self.coordinator.readings.get(IDENTIFIER)
        return bool(super().available and row and row["available"] and row["value"])

    @callback
    def _handle_coordinator_update(self):
        # The frontend refetches the image when the entity's state changes —
        # and for an ImageEntity the state *is* the image_last_updated
        # timestamp — so only mark a new image when the reading's value
        # actually changed. This relies on WhatEntity._handle_coordinator_update
        # writing state when the value lands in the coordinator's changed_ids:
        # that state write is what publishes the new timestamp.
        row = self.coordinator.readings.get(IDENTIFIER)
        value = row["value"] if row and row["available"] else None
        if value != self._last_value:
            self._last_value = value
            if value is not None:
                self._attr_image_last_updated = dt_util.utcnow()
        super()._handle_coordinator_update()

    def _async_write_ha_state(self):
        super()._async_write_ha_state()
        # The media player mirrors this entity's tokenized entity_picture in
        # its own state attributes. HA rotates image proxy tokens on a timer
        # and art can disappear without touching the readings the media
        # player gates its rewrites on, so neither reaches the player through
        # changed_ids — nudge it on every state write instead of letting it
        # serve a stale picture URL.
        player = getattr(self.coordinator, "album_art_media_player", None)
        if player is not None:
            player.async_write_ha_state()

    async def async_image(self):
        """Return the latest album art as JPEG bytes."""
        row = self.coordinator.readings.get(IDENTIFIER)
        if not row or not row["available"] or not row["value"]:
            return None
        try:
            return base64.b64decode(row["value"], validate=True)
        except (ValueError, TypeError):
            return None
