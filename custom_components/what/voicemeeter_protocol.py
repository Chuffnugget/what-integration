"""Validate Voicemeeter capabilities and index writable mixer controls."""
import re


def _number(value):
    return type(value) in (int, float) and -1e12 <= value <= 1e12


def validate_controls(channel, error):
    controls = channel.get("controls", [])
    if not isinstance(controls, list) or len(controls) > 128:
        raise error("Invalid Voicemeeter control list")
    seen = {"gain", "mute"}
    for control in controls:
        if not isinstance(control, dict):
            raise error("Invalid Voicemeeter control")
        identifier, kind = control.get("id"), control.get("type")
        if (not isinstance(identifier, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", identifier)
                or identifier in seen or not isinstance(kind, str)):
            raise error("Invalid Voicemeeter control identity")
        seen.add(identifier)
        if kind not in ("switch", "number"):
            continue  # A newer app may advertise additional entity types.
        if not isinstance(control.get("name"), str) or not 0 < len(control["name"]) <= 128:
            raise error("Invalid Voicemeeter control name")
        if kind == "switch":
            if type(control.get("value")) is not bool:
                raise error("Invalid Voicemeeter switch")
            continue
        if (not all(_number(control.get(key)) for key in ("min", "max", "step", "value"))
                or not control["min"] < control["max"] or not 0 < control["step"] <= control["max"] - control["min"]
                or not control["min"] <= control["value"] <= control["max"]
                or not isinstance(control.get("unit", ""), str) or len(control.get("unit", "")) > 32):
            raise error("Invalid Voicemeeter number")


def index_controls(mixer):
    """Index one permission-filtered mixer update for all its HA entities."""
    indexed = {}
    if not all(mixer.get(key) for key in ("enabled", "connected", "control_enabled")):
        return indexed
    for channel in mixer.get("channels", ()):
        identifier, name = channel["id"], channel["name"]
        # Gain and mute predate capability descriptors and keep their registry IDs.
        indexed[identifier, "gain"] = name, {
            "type": "number", "name": "gain", "value": channel["gain"],
            "min": -60, "max": 12, "step": 0.1, "unit": "dB",
        }
        indexed[identifier, "mute"] = name, {"type": "switch", "name": "mute", "value": channel["muted"]}
        modes = []
        selected = None
        for control in channel.get("controls", ()):
            key, kind = control["id"], control["type"]
            if identifier.startswith("bus_") and key.startswith("mode_") and kind == "switch":
                modes.append((control["name"].removeprefix("Bus mode: "), key))
                if control["value"]:
                    selected = key
            elif kind in ("number", "switch"):
                indexed[identifier, key] = name, control
        if modes:
            indexed[identifier, "bus_mode"] = name, {
                "type": "select", "name": "bus mode", "modes": modes, "value": selected,
            }
    return indexed
