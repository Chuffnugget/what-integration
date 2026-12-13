"""Install Home Assistant component requirements used by runtime tests."""

import json
from pathlib import Path
import subprocess
import sys

import homeassistant


# Importing the camera API for snapshot tests also imports the stream component.
# The exclusions test validates its response with Recorder's real config schema.
# The MQTT lifecycle test imports the real MQTT component before mocking its client.
# Use the pins from the Core version installed in this matrix job.
components = Path(homeassistant.__file__).parent / "components"
requirements = set()
for domain in ("frontend", "camera", "stream", "recorder", "mqtt"):
    manifest = components / domain / "manifest.json"
    requirements.update(json.loads(manifest.read_text(encoding="utf-8"))["requirements"])
subprocess.run([sys.executable, "-m", "pip", "install", *sorted(requirements)], check=True)
