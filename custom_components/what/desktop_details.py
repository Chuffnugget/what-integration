"""On-demand, bounded detail views for an approved Desktop entity."""
from __future__ import annotations

import asyncio
import base64
from datetime import timedelta
from io import BytesIO

from PIL import Image, ImageOps
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .desktop_controls import DesktopError, numeric


class SnapshotUnavailable(DesktopError):
    """A temporary capture failure on an otherwise available camera."""


def group_members(catalog, binding):
    """Read each direct member under this PC's grants, without expanding nested groups."""
    group = catalog.row(binding)
    if group["domain"] != "group" or not group["available"]:
        raise DesktopError("The group is unavailable.")
    state = catalog.hass.states.get(group["entity_id"])
    members = state.attributes.get("entity_id", ())
    items = []
    seen = {group["entity_id"]}
    if isinstance(members, (tuple, list)):
        for entity_id in members:
            if not isinstance(entity_id, str) or entity_id in seen:
                continue
            seen.add(entity_id)
            try:
                row = catalog.row({"entity_id": entity_id})
            except DesktopError:
                continue
            if row["available"] and row["domain"] != "action":
                items.append({key: row[key] for key in ("entity_id", "name", "state", "unit")})
                if len(items) == 50:
                    break
    return {"items": items}


def _image_preview(image, reject_placeholder=False):
    """Return a bounded still thumbnail without source metadata."""
    formats = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP", "image/gif": "GIF"}
    mime = image.content_type.partition(";")[0].strip().lower()
    fmt = formats.get("image/jpeg" if mime == "image/jpg" else mime)
    if not fmt or len(image.content) > 8 * 1024 * 1024:
        raise DesktopError("The image is too large or has an unsupported format.")
    try:
        with Image.open(BytesIO(image.content), formats=[fmt]) as source:
            if reject_placeholder and source.size == (1, 1):
                raise SnapshotUnavailable("Waiting for a picture from the camera.")
            if source.width * source.height > 16_000_000:
                raise DesktopError("The image exceeds the preview resolution limit.")
            source.thumbnail((320, 320), Image.Resampling.LANCZOS)
            pixels = ImageOps.exif_transpose(source).convert("RGBA" if source.has_transparency_data else "RGB")
            pixels.thumbnail((320, 180), Image.Resampling.LANCZOS)
            pixels.info.clear()
            output = BytesIO()
            content_type = "image/png" if pixels.mode == "RGBA" else "image/jpeg"
            pixels.save(output, format=formats[content_type])
    except DesktopError:
        raise
    except Image.DecompressionBombError as err:
        raise DesktopError("The image exceeds the preview resolution limit.") from err
    except (OSError, ValueError) as err:
        raise DesktopError("The image could not be decoded.") from err
    if output.tell() > 240_000:
        raise DesktopError("The image exceeds the preview size limit.")
    return {"image": f"data:{content_type};base64," + base64.b64encode(output.getvalue()).decode("ascii")}


async def _camera_preview(hass, state, prefer_stream):
    """Fetch only from the authorised entity, including when its still image stalls."""
    from homeassistant.components.camera import (
        CameraEntityFeature, Image as CameraImage, async_get_image, get_camera_from_entity_id,
    )

    attrs = state.attributes
    if attrs.get("snapshot_supported") is False:
        raise DesktopError("This camera only provides live video. Choose a camera that supports snapshots.")
    # Creality's go2rtc bridge can keep returning its cached JPEG during backoff.
    # Avoid starting a stream for ordinary static scenes or battery cameras.
    bridged = attrs.get("snapshot_supported") is True and "go2rtc_stream_name" in attrs
    if prefer_stream and bridged:
        try:
            # Leave time for the usual 10 s snapshot within the 15 s detail budget.
            async with asyncio.timeout(4):
                camera = get_camera_from_entity_id(hass, state.entity_id)
                if CameraEntityFeature.STREAM in camera.supported_features:
                    # HA owns the shared worker and its idle shutdown. The source
                    # URL and camera credentials never leave Home Assistant.
                    stream = camera.stream or await camera.async_create_stream()
                    if stream is not None:
                        frame = await stream.async_get_image(width=320, height=180, wait_for_next_keyframe=True)
                        if frame:
                            preview = await hass.async_add_executor_job(
                                _image_preview, CameraImage("image/jpeg", frame), True
                            )
                            return {**preview, "stream_frame": True}
        except (TimeoutError, HomeAssistantError, OSError, DesktopError):
            pass  # A stream is optional. Retry the standard snapshot route below.
    try:
        image = await async_get_image(hass, state.entity_id, width=320, height=180)
    except HomeAssistantError as err:
        # HA 2026.9 used a plain error, newer versions supply a translation key.
        if err.translation_key == "image_unavailable" or str(err) == "Unable to get image":
            raise SnapshotUnavailable("Home Assistant could not get a new snapshot.") from err
        raise DesktopError("Home Assistant could not access the camera.") from err
    return await hass.async_add_executor_job(_image_preview, image, bridged)


def _history_points(hass, entity_id):
    """Read the chart samples and their recorded units on the recorder worker."""
    from homeassistant.components.recorder import history

    now = dt_util.utcnow()
    start = now - timedelta(hours=1)
    records = history.get_significant_states(
        hass, start, now, [entity_id], significant_changes_only=False, no_attributes=False,
    )
    values = records.get(entity_id, [])
    # Inspect skipped records too, so downsampling cannot draw a line across an outage.
    indices = {i * (len(values) - 1) // 119 for i in range(120)} if len(values) > 120 else None
    points = []
    gap = False
    for index, point in enumerate(values):
        value = numeric(point.state)
        if value is None:
            gap = True
            if points and points[-1]["value"] is not None and (indices is None or index in indices):
                points.append({"time": point.last_updated.isoformat(), "value": None})
            continue
        if indices is not None and index not in indices:
            continue
        sample = {"time": point.last_updated.isoformat(), "value": value}
        if gap:
            sample["break_before"] = True
            gap = False
        unit = point.attributes.get("unit_of_measurement")
        if isinstance(unit, str) and unit:
            sample["unit"] = unit[:64]
        if point.attributes.get("device_class") == "temperature_delta":
            sample["temperature_delta"] = True
        points.append(sample)
    return {"start": start.isoformat(), "end": now.isoformat(), "points": points}


async def detail(hass, entity_id, kind, prefer_stream=False):
    if kind == "history":
        from homeassistant.components.recorder import get_instance

        return await get_instance(hass).async_add_executor_job(_history_points, hass, entity_id)
    state = hass.states.get(entity_id)
    if state is None:
        raise DesktopError("The entity is unavailable.")
    if kind == "camera" and state.domain == kind:
        return await _camera_preview(hass, state, prefer_stream)
    if kind == "image" and state.domain == kind:
        from homeassistant.components.image import async_get_image

        image = await async_get_image(hass, entity_id)
        return await hass.async_add_executor_job(_image_preview, image)
    if kind == "todo" and state.domain == "todo":
        result = await hass.services.async_call("todo", "get_items", {"status": ["needs_action", "completed"]},
            target={"entity_id": entity_id}, blocking=True, return_response=True)
        entries = result[entity_id]["items"]
        items = []
        for entry in entries[:50]:
            summary, uid, status = entry.get("summary"), entry.get("uid"), entry.get("status")
            if not isinstance(summary, str) or status not in ("needs_action", "completed"):
                continue
            items.append({"summary": summary[:256], "status": status,
                          "uid": uid if isinstance(uid, str) and len(uid) <= 255 else ""})
        return {"items": items, "has_more": len(entries) > 50}
    if kind == "calendar" and state.domain == "calendar":
        now = dt_util.utcnow()
        result = await hass.services.async_call("calendar", "get_events", {
            "start_date_time": now.isoformat(), "end_date_time": (now + timedelta(days=7)).isoformat(),
        }, target={"entity_id": entity_id}, blocking=True, return_response=True)
        return {"events": [{k: str(event[k])[:256] for k in ("start", "end", "summary") if k in event}
                           for event in result[entity_id]["events"][:32]]}
    if kind == "weather" and state.domain == "weather":
        features = state.attributes.get("supported_features", 0)
        forecast_type = next((name for flag, name in ((1, "daily"), (2, "hourly"), (4, "twice_daily")) if features & flag), None)
        if not forecast_type:
            raise DesktopError("This weather entity does not provide forecasts.")
        result = await hass.services.async_call("weather", "get_forecasts", {"type": forecast_type},
            target={"entity_id": entity_id}, blocking=True, return_response=True)
        return {"forecast": [{k: row[k] for k in ("datetime", "condition", "temperature", "templow",
                             "precipitation", "precipitation_probability") if k in row}
                             for row in result[entity_id]["forecast"][:32]]}
    raise DesktopError("This detail view is unavailable for the selected entity.")

