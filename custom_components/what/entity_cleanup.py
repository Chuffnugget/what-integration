"""Work out which entities of a PC are no longer shared and can be removed."""
import time
from .const import ALBUM_ART_ID
from .device_groups import DIAGNOSTICS

def selection_is_fresh(coordinator):
    data = coordinator.data or {}
    received = getattr(coordinator, "last_snapshot_received", None)
    # A quiet stream can legitimately go up to five minutes between snapshots.
    # Allow one advertised heartbeat plus delivery slack, never the multi-heartbeat
    # reconnect timeout. Older peers retain the original one-minute limit.
    heartbeat = data.get("publish_seconds")
    max_age = 60
    ws = getattr(getattr(coordinator, "client", None), "ws", None)
    if (type(heartbeat) in (int, float) and 1 <= heartbeat <= 300
            and getattr(ws, "closed", None) is False):
        max_age = max(max_age, heartbeat + 10)
    return (not getattr(coordinator, "_stopping", False) and not getattr(coordinator, "_route_closing", False)
            and not getattr(ws, "closed", False)
            and coordinator.last_update_success and "selected_sensor_ids" in data
            and received is not None and 0 <= time.monotonic() - received <= max_age)


def cleanup_filter(coordinator):
    """Capture the current selection for one uninterrupted registry pass."""
    if not selection_is_fresh(coordinator):
        raise ValueError("fresh_selection_required")
    data = coordinator.data or {}
    protected = set(data["selected_sensor_ids"])
    protected.update(getattr(coordinator, "readings", {}), DIAGNOSTICS)
    # Only the retired one-click cleanup button and explicitly retired Aux
    # controls are eligible. A missing/disconnected control is not obsolete.
    retired = {"beacn_" + identifier for identifier in data.get("beacn", {}).get("unsupported_controls", [])
               if identifier in {f"{kind}_{source}" for source in (5, 6) for kind in ("volume", "mute", "audience")}}
    active = {"beacn_" + control["id"] for control in data.get("beacn", {}).get("controls", [])}
    retired -= active
    prefix = coordinator.entry.unique_id + "_"

    def eligible(entity):
        if (entity.config_entry_id != coordinator.entry.entry_id or entity.platform != "what"
                or not entity.unique_id.startswith(prefix)):
            return False
        key = entity.unique_id[len(prefix):]
        if entity.domain in {"sensor", "binary_sensor"}:
            return key not in protected and not key.startswith("installation_connection_")
        if entity.domain == "image":
            return key == ALBUM_ART_ID and key not in protected
        if entity.domain in {"number", "switch"}:
            return key in retired
        return entity.domain == "button" and key == "entity_cleanup_remove"

    return eligible


def cleanup_candidates(coordinator, entries):
    eligible = cleanup_filter(coordinator)
    return [entity.entity_id for entity in entries if eligible(entity)]
