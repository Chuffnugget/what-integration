<p align="center">
  <img src="assets/what-logo.gif" width="140" alt="Animated WHAT logo">
</p>
<h1 align="center">WHAT</h1>
<p align="center"><strong>Windows Home Assistant Toolkit</strong></p>

<p align="center">
  <a href="#install-and-pair">
    <img src="https://img.shields.io/badge/HACS-Default-41BDF5.svg" alt="Available in HACS by default">
  </a>
  <a href="https://github.com/Chuffnugget/what-integration/releases">
    <img src="https://img.shields.io/github/downloads/Chuffnugget/what-integration/total?label=release%20downloads" alt="Release downloads">
  </a>
  <a href="https://github.com/Chuffnugget/what-integration/actions/workflows/validate.yml">
    <img src="https://github.com/Chuffnugget/what-integration/actions/workflows/validate.yml/badge.svg" alt="Integration validation, including HACS and hassfest">
  </a>
  <a href="https://github.com/Chuffnugget/what-integration/releases">
    <img src="https://img.shields.io/github/v/release/Chuffnugget/what-integration" alt="Latest release">
  </a>
  <a href="LICENSE">
    <img src="https://img.shields.io/badge/License-LGPL--3.0--or--later-blue.svg" alt="Licence: LGPL-3.0-or-later">
  </a>
</p>
<p align="center">
  <a href="https://www.paypal.me/chuffnugget">
    <img src="https://img.shields.io/badge/PayPal.Me-chuffnugget-00457C?logo=paypal" alt="PayPal.Me">
  </a>
  <a href="https://coff.ee/chuffnugget">
    <img src="https://cdn.buymeacoffee.com/buttons/v2/default-yellow.png" alt="Buy Me A Coffee" height="20">
  </a>
</p>

WHAT (Windows Home Assistant Toolkit) connects Windows PCs to Home Assistant for
monitoring and control. It supports Windows APIs for audio, media, displays,
notifications and Dynamic Lighting; HWiNFO and Core Temp shared memory; NVIDIA
NVML, BEACN, VB-Audio Voicemeeter, the f.lux LAN API, Corsair iCUE RGB and
Automation, and Wallpaper Engine. Custom sensors,
saved commands and an embedded Home Assistant dashboard are included. Connect
one or more Home Assistant installations through WHAT API or MQTT, and choose
which readings and controls each can access.

[Windows application](https://github.com/Chuffnugget/what-windows#readme) - install on each PC you want to connect.

![WHAT Overview showing Home Assistant connectivity, shared sensors and module status](documentation/images/what-overview.png)

This repository contains the Home Assistant integration and requires Home
Assistant 2026.9+. Each PC has a parent WHAT device, with module devices beneath
it. Entity IDs remain stable when switching between WHAT API and MQTT.

## Install and pair

### Install the Home Assistant integration

1. Open **HACS** in Home Assistant and search for **WHAT**.
2. Select the **WHAT** integration and choose **Download**.
3. Restart Home Assistant.

**If WHAT doesn't appear in search**, open the **⋮** menu in the top right of
HACS and choose **Custom repositories**. Enter
`https://github.com/Chuffnugget/what-integration`, select **Integration** as
the type and choose **Add**. Then search for **WHAT**, download it and
restart Home Assistant.

**Without HACS**, copy `custom_components/what` into
`/config/custom_components/what` and restart Home Assistant.

### Install the Windows app

Download and run the installer for each PC you want to connect.

| PC type | Installer |
| --- | --- |
| Intel / AMD (x64) | [Download x64 Setup EXE](https://github.com/Chuffnugget/what-windows/releases/latest/download/WHAT-Windows-x64-Setup.exe) |
| Windows on ARM (ARM64) | [Download ARM64 Setup EXE](https://github.com/Chuffnugget/what-windows/releases/latest/download/WHAT-Windows-arm64-Setup.exe) |

These links follow stable releases only. Until the first stable release is published,
use the [beta installers on Windows releases](https://github.com/Chuffnugget/what-windows/releases).

### Pair your PC

1. In WHAT, open **Settings > Home Assistant Installations**, configure an
   installation, then open its **Pairing** details.
2. In Home Assistant, open **Settings > Devices & services**. Configure the discovered
   PC, or choose **Add integration > WHAT**. Select **WHAT API (Recommended)** or
   **MQTT** to match the active connection in WHAT.
3. Copy the PC device ID, name, token and certificate fingerprint. WHAT API supports
   local and remote access: enter the PC address for local access, or leave it blank
   when WHAT connects to Home Assistant's HTTPS address. Discovery fills in the local
   address but still requires pairing. MQTT needs no PC address or port.
4. Enable modules and select readings in WHAT's sensor browser. Enable any required
   Home Assistant control permissions on the PC.

Discovery uses local multicast. If it is blocked, use manual pairing. Keep the
private certificate key on the PC.

## Planned features

- Linux desktop app support, with **LHAT** as a tentative name.

## Share Home Assistant entities with WHAT Desktop

Pair your PC, then pick an entity in WHAT Desktop. Lights get their brightness and colour controls, air conditioners get their temperature and mode controls, and sensors show readings. By default the pairing can operate supported entities you add later, too. You can choose view-only access or restrict controls to selected entities. Each Home Assistant installation manages its own PCs. [Set up Desktop access and saved actions](documentation/DESKTOP.md)

With integration 0.0.6 or later and Windows beta.11 or later, WHAT Desktop loads more results
as you scroll. It can also show the shared entities for a device in a supported
dashboard card. A device ID alone gives the PC no extra permissions. Existing
sharing and action restrictions apply to each result. Reopen the search to
pick up newly registered entities immediately. A shared WHAT Display arrangement
sensor lets Desktop draw a read-only monitor diagram. The preview includes
screen numbers, sizes, positions and primary status. It omits hardware IDs.

Integration 0.0.8 keeps an unavailable registry-bound widget separate from a
name-only widget when Home Assistant reuses an entity name. Windows beta.13
also recognises stale replies from earlier companions.

Integration 0.0.7 and later support selecting entities shared by name before
Home Assistant assigned their registry IDs. A saved widget keeps its original
registry identity if another entity later reuses the same name.

WHAT CPU usage, process memory and uptime are built-in PC diagnostics. The
paired app sends them with its status on the active connection. They keep their
existing Home Assistant entities independently of optional sensor sharing.

## Dashboard cards

Add **WHAT Sensor Panel** from the dashboard card picker to show compact sensor
tiles and history lines. Choose each sensor, label, colour and graph setting in
the visual editor. Slots are generic, with optional suggestions for CPU temperature,
load, memory and other readings. When all selected readings are unavailable, the card shows
the PC's hostname with an offline display. No extra frontend plugins are needed.

[Sensor graph setup and options](documentation/SENSOR-GRAPH-CARD.md) ·
[Interactive display layout card](documentation/DISPLAY-CARD.md)

## Multiple Home Assistant Installations

Use **WHAT > Settings > Home Assistant Installations** to add, name, edit,
enable, disable or delete API and MQTT connections. Each has separate pairing
details and connects independently. Both API and MQTT settings can be saved in
the same installation. Choose **Active Connection** in WHAT to switch; the
integration verifies the new route without re-pairing or reloading. Failed checks
retain the previous connection. Use one entry per Home Assistant server. Select the matching installation before
copying its token. Remote API and MQTT pairing can be completed without direct
PC access. See [remote API setup](documentation/REMOTE.md) and
[MQTT setup](documentation/MQTT.md).

## Sensors and controls

Windows beta.11 adds a WHAT group for app and module status, read-only OBS
Studio readings and PC connectivity readings. Enable the modules on Windows
and select individual sensors for sharing in the Sensor Browser. Check the
selected scene names and network details before enabling cloud sharing. DNS
and ping are manual tools on the PC. The Windows Update restart flag keeps
its existing entity ID and can be collected separately from the update count
in Windows module settings.

WHAT supports Windows readings and controls, HWiNFO, Core Temp, NVIDIA NVML,
BEACN, Voicemeeter, f.lux, iCUE RGB, iCUE Automation and Wallpaper Engine. Availability depends on
hardware, source applications and the permissions enabled in WHAT.

The **f.lux** device reports colour temperature and relative brightness, plus
Hue colour temperature and unit fade when f.lux supplies them. You can use these
readings to make your desk lights follow your PC’s evening lighting schedule.
Extended Controls adds action buttons and saved schedule targets on compatible
Windows installations. [Set up f.lux](documentation/ENTITIES.md#flux)

For Voicemeeter, enable the module in WHAT and select the readings to share in
**Sensors**. To control the mixer from Home Assistant, enable **Allow Home
Assistant Control** on the PC. Its **Voicemeeter** device shows gain and mute
for each input strip and output bus, plus the routing, solo, EQ and other
controls available on that mixer edition. Output buses have a mode selector.
Gain, mute, solo, bus mode and three-band EQ are enabled by default. On the
Voicemeeter device page, open the disabled entities list to enable individual
bus routes and advanced controls. Permissions apply separately to each
installation over WHAT API and MQTT. Controls become unavailable when the
mixer goes offline or you revoke access. [Voicemeeter entity reference](documentation/ENTITIES.md#vb-audio-voicemeeter)

Controls include media and volume, power plans, display layouts, notifications,
lighting and optional keyboard, mouse or shell actions. Individual LED entities
are disabled by default. Disconnected or unsupported features become unavailable.

With integration 0.0.9 and a DDC/CI-capable WHAT app, enable monitor controls
under **Modules → Windows → Displays** and select **Allow Home Assistant to
control monitors**. For cloud connections, also select **Allow monitor control
over cloud connections**. The Windows device gains brightness and contrast
sliders and an input selector where supported.
[Monitor setup and automation example](documentation/DISPLAYS.md#monitor-controls-over-ddcci)

Create custom readings on WHAT's **Sensors** page and saved commands on its
**Commands** page. Their IDs survive renaming. HA receives selected readings;
scripts and definitions stay on the PC. Saved commands start local-only. Allow
HA execution both globally and for each command you want exposed as an HA button.
Cloud execution also needs permission for that command and the Custom module.
HA-supplied shell commands use a separate, broader permission.

`what.send_notification` supports images, action buttons and replies with the
installed app. Button replies fire `what_notification_action`, including the
PC device ID, notification ID, action and reply. Reusing a notification ID
replaces its previous notification. Old action frames are not replayed when HA
reloads or changes transport.

Enable Speech and Audio in the Windows module to use `what.speak` with installed
Windows voices, or send HA TTS and media-source audio to the separate
**Announcements** media player. Audio URLs must be reachable from the PC;
reverse WebSocket connections use HA's external HTTPS URL for HA-hosted audio.
Update both the app and integration to use these features.

Core Temp supplies CPU readings. HWiNFO supports a broader range of motherboard,
memory, GPU and drive sensors. WHAT reads their shared memory without changing
their hardware polling rate. Temperatures are normalised to Celsius; distance to
TjMax has its own reading.

See [Entities and actions](documentation/ENTITIES.md) for automation examples and control limits.

## Connections

WHAT API uses authenticated TLS WebSockets over the local network or your Home
Assistant HTTPS endpoint, including Nabu Casa. MQTT uses your broker and requires
Home Assistant's MQTT integration. Configure the available routes in WHAT and
choose one active connection per installation. Both methods use the same WHAT
entities.

Keep the existing WHAT entry when changing transport. This preserves the PC's
entity IDs, automations and history. See [Remote setup](documentation/REMOTE.md) and
[MQTT setup](documentation/MQTT.md).

## Monitor manager

The display layout card loads automatically. Add a manual dashboard card using
the PC's Display arrangement entity:

```yaml
type: custom:what-display-layout-card
entity: sensor.YOUR_PC_display_arrangement
title: Monitor manager
```

Drag monitors to arrange them, choose modes and rotation, or enable mirroring.
**Apply layout** sends the staged changes to Windows. See the
[card guide](documentation/DISPLAY-CARD.md) and [display controls](documentation/DISPLAYS.md).

## Updates and troubleshooting

Update through HACS when available, or replace `custom_components/what`, then
restart HA. Keep existing WHAT entries. Refresh the browser after display-card
updates, and update both components when a feature requires a newer protocol.

For unavailable entities, check that WHAT is running, the connection is
authenticated, and the source module and permissions are enabled. WHAT's
Diagnostics page shows connection errors and can prepare a report for review.
Reports are not uploaded automatically.

The parent PC device shows connection uptime, transport, remote-access permission,
endpoint scope and published/unavailable counts. Uptime resets after a disconnect
or reload. Remote-access permission does not establish Internet reachability.

## Connection recovery

WHAT creates a notice in **Settings > System > Repairs** if the paired PC presents
an unexpected certificate or identity, uses an incompatible protocol, or sends
invalid data. Ordinary offline PCs continue reconnecting without a repair notice.
A working MQTT or reverse connection can remain available while the direct route
needs attention. Each notice clears when its affected route recovers.

For a changed certificate, check the intended PC in person and copy its current
fingerprint from WHAT. Choose **Reconfigure** on the existing WHAT entry in HA.
Do not delete the entry or accept a certificate from an unfamiliar PC. A rejected
token starts HA's reauthentication flow. Both flows retain device IDs, entity IDs
and custom names. Protocol mismatches require compatible app and integration
versions. Replacing a PC with a different identity requires a separate pairing.

Discovery can update a paired PC's address after a DHCP change, but only after
verifying its existing certificate, token and PC identity. An unverified
advertisement cannot replace the stored address or credentials.

## Download diagnostics

Open WHAT under **Settings > Devices & services**, open the entry's menu and
choose **Download diagnostics**. The report includes connection modes, recent
failure categories, module availability and counts, permissions, app statistics,
and reported version numbers. Missing versions appear as `null`; the integration
does not guess versions that the Windows app has not supplied.

Reports exclude addresses, tokens, fingerprints, sensor values, command contents,
notification text and file paths. They remain available if setup fails. To capture
a connection failure in more detail, use the debug logging steps below.

## Remove WHAT

In **Settings > Devices & services > WHAT**, delete each PC entry you no longer
need. This unloads its connections and removes its entity registrations and
customizations. It also clears that PC's repair notices. Recorder history follows
HA's normal retention policy.

After removing every WHAT entry, remove the integration through HACS, or delete
`/config/custom_components/what` for a manual installation, then restart HA.
Windows app settings are separate and are kept. To keep a PC paired and remove
only unshared entities, use the cleanup controls instead.

## Keep live readings without recording history

For frequently changing readings such as individual CPU cores, an administrator
can open **Developer tools → Actions → WHAT → Generate Recorder exclusions**
(`what.recorder_exclusions`). Choose WHAT sensors or binary sensors from one
or more PCs and run the action. The response shows YAML using the current
entity IDs, including any you renamed. Running the action changes nothing.

To use the preview, back up your configuration and copy the response into
`configuration.yaml`. If you already have a `recorder:` section, merge the
selected IDs into its `exclude.entities` list. Keep existing filters and avoid
duplicate YAML keys. Check the configuration before restarting Home Assistant.

Excluded sensors still update in dashboards and automations. Future history
and graphs that depend on Recorder will have gaps. Existing history follows
the usual retention policy. Remove an ID from the list to resume recording,
or update it after renaming an entity. To reduce live update traffic as well,
choose **Balanced** or **Efficient** under **Settings → Home Assistant
Installations → Sensor Updates** in WHAT on the PC. Check **Diagnostics →
Sensor Publishing** after a minute to compare outgoing changes by sensor.

## Entity cleanup

Open **Settings > Devices & services > WHAT**, find the paired PC and select
**Configure > Entity cleanup**. Review the IDs across all pages and confirm
the total. The default review covers enabled entities. Disabled entities have
a separate review because removing them frees no enabled slots.

The PC device's **Preview Entity Cleanup** button gives a read-only summary.
To remove entries, use **Configure** or the updated Windows app under
**Settings > Home Assistant Entities**. Both require local sharing.

Cleanup preserves selected readings even when unavailable, supported controls,
diagnostics and other PCs. Only the reviewed entities can be removed; selection
is checked again before removal. Removed entities lose their registrations and
custom settings, but recorder history is not erased. See
[Modules and cleanup](documentation/MODULES-AND-CLEANUP.md).

## Validation and releases

For the fast tests, install dependencies with
`python -m pip install pytest aiohttp voluptuous PyYAML Pillow`, then run
`python -m pytest -q tests --ignore=tests/ha_runtime`.
For real entity registration, reconnect metadata, reload and unload checks, use
a separate Linux environment with Python 3.14, `homeassistant==2026.9.0`,
`pytest` and `pytest-asyncio`. Run `python scripts/install_ha_test_dependencies.py`
to install the matching Home Assistant frontend, then run
`python -m pytest -q tests/ha_runtime`.
The tests use a temporary HA configuration and simulated PCs. They cover setup,
reauthentication, discovery changes, recovery notices, diagnostics and lifecycle.
CI runs them against both the minimum supported HA and the latest stable release.

Validation runs on pushes to `main`, pull requests targeting `main`, and manual
dispatch. It covers Python tests, the display card, Home Assistant's Hassfest and
HACS repository validation. The release workflow runs the same checks before
publishing a version tag.

Tag the version in `custom_components/what/manifest.json`. A validated tag run
creates a release and attaches `what.zip`, which contains the integration files
HACS needs. Manual branch runs validate without publishing. HACS download counts
come from the selected GitHub release asset and are not unique-user counts.

Before tagging both repositories, run Windows Build-All with both checkouts
present. It compares the bundled integration contract and tests the new Windows
executable against it. Windows CI uses the committed contract copy; no
cross-repository token is required.

## Debug Logging

For connection troubleshooting, open WHAT's integration menu in Home Assistant
and choose **Enable debug logging**. Reproduce the problem, then disable debug
logging to download the log. WHAT logs connection attempts, transport changes,
protocol failures and command timing. It does not log pairing tokens, command
arguments, command output or sensor values. A healthy-stream summary appears at
most once a minute; malformed MQTT frame reports are limited to once every
30 seconds per session. The WHAT device's Diagnostic Logging switch controls the
Windows app's log separately.

## Documentation

- [Entities and actions](documentation/ENTITIES.md), [Modules and cleanup](documentation/MODULES-AND-CLEANUP.md)
- [Remote API setup](documentation/REMOTE.md), [MQTT setup](documentation/MQTT.md)
- [Displays](documentation/DISPLAYS.md), [Display layout card](documentation/DISPLAY-CARD.md)
- [BEACN](documentation/BEACN.md), [Wallpaper Engine](documentation/WALLPAPER_ENGINE.md)
- [Notifications](documentation/NOTIFICATIONS.md), [Keyboard and mouse](documentation/INPUT.md)
- [Protocol](documentation/PROTOCOL.md), [Release history](https://github.com/Chuffnugget/what-integration/releases)
- [Windows app](https://github.com/Chuffnugget/what-windows#readme)

## Licence

The integration is [LGPL-3.0-or-later](LICENSE), as declared in [COPYRIGHT](COPYRIGHT).
[COPYING.GPL-3.0](COPYING.GPL-3.0) supplies the GPL terms incorporated by LGPL v3.
Third-party assets retain their own terms.

WHAT is an independent project. It is not affiliated with or endorsed by Microsoft,
NVIDIA, HWiNFO/REALiX, Corsair, BEACN, the Wallpaper Engine developers or Home
Assistant. Product names and logos belong to their respective owners.

## WHAT App Controls in Home Assistant

The parent PC device, such as **WHAT · DESKTOP-PC**, includes:

- **Connection - Name**: one status diagnostic for every installation configured in WHAT, including other Home Assistant servers. Attributes show its transport, sharing scope, connection start and last reply. Addresses and credentials are not shared. These reported states become unavailable if this Home Assistant loses contact with WHAT. Renaming preserves entity IDs; deleting an installation leaves its diagnostic unavailable and keeps its history.
- **Diagnostic Logging**: changes WHAT's activity logging. Memory dumps remain a separate local setting.
- **Publishing Interval** sets the normal interval in milliseconds, from 100 to 60000. Changing it from HA selects **Custom** and keeps the Fast interval and individual sensor overrides. Normal cannot be shorter than Fast. Collection and the connection heartbeat stay the same.
- **WHAT Update**: installed version, latest checked release, update channel, last check time and a GitHub release link. It follows the app's update checks. Install updates from WHAT on the PC.
- **App Uptime** and **Last Seen**: WHAT's running time and the time HA last received data. Last Seen remains visible after disconnection.
- **WHAT CPU Usage** and **WHAT Memory Usage**: sampled every five seconds for WHAT.exe. CPU uses a 0-100% scale across all logical processors; memory is the working set in MiB. Helper processes are excluded.
- **Restart WHAT**: restarts the app, keeping its profile and settings. It does not restart Windows. Restart is unavailable during an update operation.

To allow setting changes and restarts, enable **Allow Home Assistant to Manage WHAT**
in the Windows app under **Settings > Pairing and Security**. It is off by default
and applies to authenticated local, remote and MQTT connections. Diagnostics do not
need this permission. Module permissions and transport setup remain in the app.

Update both WHAT and the integration to use these entities. App Uptime retains
its existing unique ID when moved from the Windows module to the parent PC.

## Leaving launched applications running

Saved commands have a **Leave Launched Apps Running** option in WHAT's command
editor. The `what.run_command` action accepts `leave_running: true` for inline
PowerShell, PowerShell 7 and CMD commands. It is off by default and is not supported
for WSL or custom sensors. Set the option in WHAT for named commands; Home Assistant
cannot override their saved definitions.

The shell must exit successfully within its timeout. Only then may its child
applications remain running. Failure, cancellation, permission revocation before
completion and timeout still terminate the command and its children. After a
successful release, WHAT stops collecting output and cannot cancel those apps.

For example, `Start-Process notepad` with `leave_running: true` keeps the launched
application open after PowerShell exits. A command that never finishes still times out.
