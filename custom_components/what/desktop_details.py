"""On-demand, bounded detail views for an approved Desktop entity."""
from __future__ import annotations

import asyncio
import base64
from datetime import timedelta
from io import BytesIO
import json
from statistics import median
from typing import NamedTuple

from PIL import Image, ImageOps
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .desktop_catalog import DOMAIN_ATTRIBUTES
from .desktop_controls import PUBLIC_ATTRIBUTES, DesktopError, numeric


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


class _HistoryOptions(NamedTuple):
    hours: float
    limit: int
    attribute: str
    period: str | None
    stats: list[str]
    buckets: int | None
    aggregate: str
    state_map: frozenset[str]


def _history_options(options, domain=""):
    """Accept only bounded presentation settings. The binding always supplies the target."""
    hours = options.get("hours", 1)
    limit = options.get("sample_limit", 120)
    period = options.get("period")
    stats = options.get("stat_types", ["mean"])
    attribute = options.get("attribute", "")
    buckets = options.get("buckets")
    aggregate = options.get("aggregate_func", "avg")
    state_map = options.get("state_map", [])
    if type(limit) is not int or not 2 <= limit <= 720:
        raise DesktopError("Choose a history sample limit between 2 and 720.")
    if period is not None:
        if period not in ("5minute", "hour", "day", "week", "month", "year") or attribute:
            raise DesktopError("Choose a supported statistics period for an entity state.")
        if not isinstance(stats, list) or not 1 <= len(stats) <= 6 or any(
            stat not in ("min", "mean", "max", "sum", "state", "change") for stat in stats
        ):
            raise DesktopError("Choose numeric recorder statistics.")
    if type(hours) not in (int, float) or not 0.05 <= hours <= (8784 if period else 24):
        raise DesktopError("Choose up to 24 hours of history or 366 days of statistics.")
    if period == "5minute" and hours > 24 * 31:
        raise DesktopError("Choose hourly or coarser statistics for more than 31 days.")
    if buckets is not None and (
        type(buckets) is not int or not 2 <= buckets <= limit or period
        or aggregate not in ("avg", "median", "min", "max", "first", "last", "sum", "diff", "delta")
    ):
        raise DesktopError("Choose a valid history grouping and sample count.")
    public = DOMAIN_ATTRIBUTES.get(domain, PUBLIC_ATTRIBUTES)
    if not isinstance(attribute, str) or (attribute and attribute not in public):
        raise DesktopError("Choose a public numeric attribute.")
    if (not isinstance(state_map, list) or len(state_map) > 128
            or any(not isinstance(v, str) or len(v) > 128 for v in state_map)
            or (state_map and (period or buckets))):
        raise DesktopError("Choose up to 128 short state labels for ungrouped history.")
    return _HistoryOptions(hours, limit, attribute, period, stats, buckets, aggregate, frozenset(state_map))


def _sample_indices(size, limit):
    if size <= limit:
        return None
    return {i * (size - 1) // (limit - 1) for i in range(limit)}


def _statistics_points(hass, entity_id, start, now, period, stats, limit):
    from homeassistant.components.recorder.statistics import get_display_unit, get_metadata, statistics_during_period

    # Recorder converts statistics to the sensor's display unit, or keeps
    # the stored unit while the sensor is offline. Pin that choice for the
    # duration of this query so Desktop can safely apply its own conversion.
    metadata = get_metadata(hass, statistic_ids={entity_id})
    if entity_id not in metadata:
        return {"start": start.isoformat(), "end": now.isoformat(), "points": [], "period": period}
    info = metadata[entity_id][1]
    unit_class = info["unit_class"]
    unit = get_display_unit(hass, entity_id, unit_class, info["unit_of_measurement"])
    units = {unit_class: unit} if unit_class and unit else None
    # HA aligns calendar periods itself. For shorter periods its query
    # filters by start timestamp, so include the partial first bar too.
    query_start = start
    if period in ("5minute", "hour"):
        minutes = 5 if period == "5minute" else 60
        query_start = start.replace(minute=start.minute // minutes * minutes, second=0, microsecond=0)
    records = statistics_during_period(hass, query_start, now, {entity_id}, period, units, set(stats))
    rows = records.get(entity_id, [])
    if unit:
        # Allow for all six statistics and the escaped display unit inside
        # the Desktop transport's 512 KiB frame limit.
        unit = unit[:64]
        limit = min(limit, 480_000 // (512 + len(json.dumps(unit))))
    indices = _sample_indices(len(rows), limit)
    points = []
    previous_end = None
    skipped_missing = set()
    gap = False
    for index, row in enumerate(rows):
        stamp = row["start"]
        if previous_end is not None and stamp > previous_end + 1:
            gap = True
        previous_end = row.get("end")
        if indices is not None and index not in indices:
            # A period may have a max but no mean. Decimation must not
            # connect the missing series or interrupt its valid neighbours.
            skipped_missing.update(stat for stat in stats if numeric(row.get(stat)) is None)
            continue
        point = {"time": dt_util.utc_from_timestamp(stamp).isoformat(),
                 "stats": {stat: numeric(row.get(stat)) for stat in stats}}
        if unit:
            point["unit"] = unit
        if unit_class == "temperature_delta":
            point["temperature_delta"] = True
        if skipped_missing:
            missing = [stat for stat in stats if stat in skipped_missing and point["stats"][stat] is not None]
            if missing and not gap:
                point["break_stats"] = missing
            skipped_missing.clear()
        if previous_end is not None and previous_end > stamp:
            # Calendar periods can vary in length, including across DST.
            point["duration_ms"] = round((previous_end - stamp) * 1000)
        point["value"] = point["stats"][stats[0]]
        if gap:
            point["break_before"] = True
            gap = False
        points.append(point)
    return {"start": start.isoformat(), "end": now.isoformat(), "points": points, "period": period}


def _aggregate(samples, mode):
    if mode == "min":
        return min(samples)
    if mode == "max":
        return max(samples)
    if mode == "first":
        return samples[0]
    if mode == "last":
        return samples[-1]
    if mode == "median":
        return median(samples)
    if mode == "diff":
        return samples[-1] - samples[0]
    if mode == "delta":
        return max(samples) - min(samples)
    total = sum(samples)
    return total if mode == "sum" else total / len(samples)


def _bucket_points(values, start, now, buckets, mode, limit):
    """Aggregate before decimation so short spikes and outages survive on dense sensors."""
    width = (now - start).total_seconds() / buckets
    groups = []
    samples = []
    last = None
    previous = None
    missing_since = None
    for stamp, value, unit, delta in values:
        key = (min(buckets - 1, max(0, int((stamp - start).total_seconds() / width))), unit, delta)
        if samples and (key != previous or value is None):
            groups.append((last, numeric(_aggregate(samples, mode)), previous[1], previous[2], missing_since is not None))
            samples = []
            missing_since = None
        if value is None:
            if missing_since is None:
                missing_since = stamp
            continue
        previous = key
        last = stamp
        samples.append(value)
    if samples:
        groups.append((last, numeric(_aggregate(samples, mode)), previous[1], previous[2], missing_since is not None))
    elif missing_since is not None and groups:
        # Reserve a slot before decimation. The next valid point may arrive
        # as a live Desktop update, outside this history response.
        groups.append((missing_since, None, None, False, False))
    # Unit changes or outages may split a bucket into multiple groups.
    indices = _sample_indices(len(groups), limit)
    gap = False
    for index, (stamp, value, unit, delta, broken) in enumerate(groups):
        gap |= broken or value is None
        if indices is not None and index not in indices:
            continue
        if gap and value is not None:
            yield stamp, None, None, False
        yield stamp, value, unit, delta
        gap = False


def _history_values(values, entity_id, attribute, state_map):
    text = entity_id.startswith(("text.", "input_text."))
    for point in values:
        # A helper may have been changed from password to plain text. Its
        # current grant does not make old masked values or attributes public.
        if point.state in ("unavailable", "unknown") or (text and point.attributes.get("mode") != "text"):
            yield point.last_updated, None, None, False
            continue
        raw = point.attributes.get(attribute) if attribute else point.state
        if state_map and isinstance(raw, bool) and str(raw).lower() in state_map:
            value = str(raw).lower()
        elif state_map and isinstance(raw, str) and raw in state_map:
            # Only echo the exact labels requested by the chart. The same
            # mapping is applied to live and recorded readings in Desktop.
            value = raw
        elif isinstance(raw, str) and raw in ("on", "off"):
            # Graph.numeric uses the same fallback for live readings from
            # every domain, including lights and fans. Explicit maps win.
            value = 1 if raw == "on" else 0
        else:
            value = numeric(raw)
        unit = None if attribute else point.attributes.get("unit_of_measurement")
        delta = not attribute and point.attributes.get("device_class") == "temperature_delta"
        yield point.last_updated, value, unit[:64] if isinstance(unit, str) else None, delta


def _fit_raw_history(points):
    """Keep long escaped state labels and units within one Desktop reply."""
    if len(points) < 160 or len(json.dumps(points)) <= 480_000:
        return points
    # Include room for separators and a possible new break_before flag.
    limit = 480_000 // (max(len(json.dumps(p)) for p in points) + 32)
    indices = _sample_indices(len(points), limit)
    kept = []
    gap = False
    for i, point in enumerate(points):
        gap |= point["value"] is None or point.get("break_before", False)
        if i in indices:
            if gap and point["value"] is not None:
                point["break_before"] = True
            kept.append(point)
            gap = False
    return kept


def _history_points(hass, entity_id, options=None):
    """Read the chart samples and their recorded units on the recorder worker."""
    from homeassistant.components.recorder import history

    now = dt_util.utcnow()
    hours, limit, attribute, period, stats, buckets, aggregate, state_map = options or _history_options({})
    start = now - timedelta(hours=hours)
    if period:
        return _statistics_points(hass, entity_id, start, now, period, stats, limit)
    records = history.get_significant_states(
        hass, start, now, [entity_id], significant_changes_only=False, no_attributes=False,
    )
    values = records.get(entity_id, [])
    readings = _history_values(values, entity_id, attribute, state_map)
    if buckets:
        readings = _bucket_points(readings, start, now, buckets, aggregate, limit)
    # Inspect skipped records too, so downsampling cannot draw a line across an outage.
    indices = None if buckets else _sample_indices(len(values), limit)
    points = []
    gap = False
    due = False
    outage = None
    for index, (stamp, value, unit, delta) in enumerate(readings):
        # If a raw sampling slot lands on an outage, use the next valid
        # reading. Otherwise a sparse series can disappear entirely. Collapse
        # missed slots so the final gap or endpoint still fits the limit.
        if indices is not None and index in indices:
            due = True
        if value is None:
            gap = True
            if outage is None:
                outage = stamp
            if not buckets and indices is None and points and points[-1]["value"] is not None:
                points.append({"time": stamp.isoformat(), "value": None})
            continue
        outage = None
        if indices is not None and not due:
            continue
        due = False
        sample = {"time": stamp.isoformat(), "value": value}
        if gap:
            sample["break_before"] = True
            gap = False
        if unit:
            sample["unit"] = unit
        # A grouped change is a difference, even on an absolute temperature
        # sensor. Do not add the Fahrenheit / Kelvin offset during conversion.
        if delta or (buckets and aggregate in ("diff", "delta") and unit in ("°C", "°F", "K")):
            sample["temperature_delta"] = True
        points.append(sample)
    if (buckets or indices is not None) and outage is not None and points:
        points.append({"time": outage.isoformat(), "value": None})
    result = {"start": start.isoformat(), "end": now.isoformat(), "points": _fit_raw_history(points)}
    if buckets:
        result["aggregate_func"] = aggregate
    if attribute:
        result["attribute"] = attribute
    return result


async def detail(hass, entity_id, kind, prefer_stream=False, history_options=None):
    if kind == "history":
        from homeassistant.components.recorder import get_instance

        options = _history_options(history_options or {}, entity_id.partition(".")[0])
        if options.period and not entity_id.startswith("sensor."):
            raise DesktopError("Choose a sensor with recorded statistics.")
        return await get_instance(hass).async_add_executor_job(_history_points, hass, entity_id, options)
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

