"""Constants for WHAT."""
DOMAIN = "what"
DEFAULT_PORT = 48765
CONF_TOKEN = "token"
CONF_FINGERPRINT = "fingerprint"
PROTOCOL_VERSION = 2
ALBUM_ART_ID = "win_media_album_art"
ALBUM_ART_SIGNAL = "what_album_art_{}"


class ReadingContext(str):
    """Coordinator subscription to a single PC reading."""
