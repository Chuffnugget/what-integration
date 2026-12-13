"""Constants for WHAT."""
DOMAIN = "what"
DEFAULT_PORT = 48765
CONF_TOKEN = "token"
CONF_FINGERPRINT = "fingerprint"
PROTOCOL_VERSION = 2


class ReadingContext(str):
    """Coordinator subscription to a single PC reading."""
