"""Read-only copies of explicitly shared Lovelace dashboards for WHAT Desktop."""
from __future__ import annotations

from base64 import b64encode
from dataclasses import dataclass
import json
import re
from urllib.parse import unquote

import yaml
from homeassistant.components.lovelace.const import LOVELACE_DATA, ConfigNotFound
from homeassistant.components.lovelace.dashboard import LovelaceStorage, LovelaceYAML

from .desktop_catalog import DASHBOARD_IMPORT, VIEW_ALL
from .desktop_controls import DesktopError

_PATH = re.compile(r"[a-z0-9_-]{1,256}")
_MAX_BYTES = 2 * 1024 * 1024
_CHUNK_BYTES = 192 * 1024
_TOO_LARGE = "This dashboard exceeds the 2 MiB import limit. Copy individual views instead."
_AUTOMATIC = "This dashboard has no saved views. Choose a dashboard with manually configured views."
_PRIVATE = "This dashboard may contain credentials. Remove them before importing."
_CREDENTIAL_KEYS = frozenset({
    "password", "passwd", "authorization", "apikey", "xapikey", "token", "accesstoken",
    "refreshtoken", "authsig", "authtoken", "privatekey", "clientsecret", "secret", "pin", "code",
    "passcode", "xauthtoken", "xaccesstoken", "apitoken", "apisecret",
    "cookie", "setcookie", "proxyauthorization", "apipassword", "passphrase",
})
_CREDENTIAL_TEXT = re.compile(
    r"//[^/\s?#]+@|(?:[?&#;]|&amp;)(?:(?:x[-_]?)?(?:(?:access|refresh|api|auth)[_-]?)?token"
    r"|(?:x[-_]?)?api[_-]?(?:key|secret|password)|client[_-]?secret|auth[_-]?sig|password|passcode"
    r"|(?:x[-_](?:amz|goog)[-_])?signature|sig)="
    r"|\b(?:proxy-)?authorization[ \t]*:[ \t]*\S+"
    r"|\bbearer\s+\S+|-----BEGIN [A-Z ]*PRIVATE KEY-----",
    re.IGNORECASE,
)


def allowed(options):
    """Legacy defaults for entity browsing do not confer permission to copy a board."""
    return options.get(DASHBOARD_IMPORT) is True and options.get(VIEW_ALL) is True


def _registry(hass):
    """Only resolve IDs in Core's live registry, never a client-provided path."""
    data = hass.data.get(LOVELACE_DATA)
    dashboards = getattr(data, "dashboards", None)
    if not isinstance(dashboards, dict) or hass.config.recovery_mode:
        raise DesktopError("Home Assistant dashboards are unavailable. Try again after startup.")
    result = {}
    for key, source in dashboards.items():
        if not isinstance(source, (LovelaceStorage, LovelaceYAML)):
            continue
        if key is None:
            # Core prefers the named lovelace dashboard after default migration.
            if "lovelace" in dashboards or source.config is not None:
                continue
            result[""] = ("Overview", source)
            continue
        if not isinstance(key, str) or not _PATH.fullmatch(key):
            continue
        metadata = source.config
        if not metadata or metadata.get("require_admin") is not False or metadata.get("url_path") != key:
            continue
        title = str(metadata.get("title") or "").strip() or key
        if _CREDENTIAL_TEXT.search(unquote(title)):
            title = key
        result[key] = (title[:128], source)
    return result


@dataclass(slots=True)
class DashboardReply:
    """Keep the source identity and access check through the last socket write."""

    sources: dict
    parts: list[dict]

    def current(self, hass):
        try:
            registry = _registry(hass)
        except DesktopError:
            return False
        return all(registry.get(key) == value for key, value in self.sources.items())


def _check_private(value, seen, depth=0):
    """Block common inline secrets. Free text can still contain personal data."""
    if depth > 64:
        raise DesktopError("This dashboard is too deeply nested to import.")
    if isinstance(value, str):
        if _CREDENTIAL_TEXT.search(unquote(value)):
            raise DesktopError(_PRIVATE)
    elif isinstance(value, (list, dict)) and id(value) not in seen:
        seen.add(id(value))
        if isinstance(value, dict):
            for key, item in value.items():
                # Some action editors save a numeric PIN as zero.
                if (item or type(item) in (int, float)) and re.sub(r"[-_ ]", "", str(key).lower()) in _CREDENTIAL_KEYS:
                    raise DesktopError(_PRIVATE)
                _check_private(key, seen, depth + 1)
                _check_private(item, seen, depth + 1)
        else:
            for item in value:
                _check_private(item, seen, depth + 1)


def _encode(config):
    """Bound the expanded JSON, including YAML aliases, before making frames."""
    if not isinstance(config, dict) or not isinstance(config.get("views"), list) or not config["views"]:
        raise DesktopError(_AUTOMATIC)
    _check_private(config, set())
    payload = bytearray()
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    for segment in encoder.iterencode(config):
        payload.extend(segment.encode("utf-8"))
        if len(payload) > _MAX_BYTES:
            raise DesktopError(_TOO_LARGE)
    parts = (len(payload) + _CHUNK_BYTES - 1) // _CHUNK_BYTES
    return [
        {"part": index, "parts": parts,
         "chunk": b64encode(payload[offset:offset + _CHUNK_BYTES]).decode("ascii")}
        for index, offset in enumerate(range(0, len(payload), _CHUNK_BYTES))
    ]


def _read_yaml(path):
    # Core's LovelaceYAML.async_load resolves !secret and !env_var. Read only
    # the configured dashboard itself and reject all file and secret tags.
    with open(path, "rb") as stream:
        content = stream.read(_MAX_BYTES + 1)
    if len(content) > _MAX_BYTES:
        raise DesktopError(_TOO_LARGE)
    try:
        return _encode(yaml.safe_load(content))
    except yaml.YAMLError:
        raise DesktopError("Use a standalone YAML dashboard without !include, !env_var or !secret tags.") from None


async def prepare(hass, msg):
    """Fetch only the chosen board. Never evaluate cards, templates or actions."""
    registry = _registry(hass)
    if msg["op"] == "dashboard_list":
        if len(registry) > 256:
            raise DesktopError("This installation has more than 256 shared dashboards. Copy individual views instead.")
        # Avoid presenting Core's generated Overview or Map as the first
        # choice. Do not load every custom dashboard or resolve YAML tags
        # while browsing. Custom strategies are detected on selection.
        for key in ("", "lovelace", "map"):
            if key not in registry:
                continue
            _, source = registry[key]
            if isinstance(source, LovelaceStorage):
                try:
                    info = await source.async_get_info()
                except Exception:
                    info = {}
                if not info.get("views"):
                    del registry[key]
        rows = [{"url_path": key, "title": title} for key, (title, _) in registry.items()]
        return DashboardReply(registry, [{"dashboards": rows}])

    key = msg.get("url_path")
    if not isinstance(key, str) or key not in registry:
        raise DesktopError("This dashboard is unavailable. Refresh the dashboard list.")
    _, source = registry[key]
    try:
        if isinstance(source, LovelaceYAML):
            parts = await hass.async_add_executor_job(_read_yaml, source.path)
        else:
            config = await source.async_load(False)
            parts = await hass.async_add_executor_job(_encode, config)
    except ConfigNotFound:
        raise DesktopError(_AUTOMATIC) from None
    except DesktopError:
        raise
    except Exception:
        # Parser and storage exceptions can contain credentials, paths and YAML.
        raise DesktopError("Home Assistant could not read this dashboard. Check its configuration.") from None
    return DashboardReply({key: registry[key]}, parts)
