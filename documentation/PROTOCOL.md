# WHAT Protocol v2

## WHAT Desktop reverse channel

Both peers advertise `desktop_v1` during authentication. The integration sends
`desktop_ready` after selecting the active route for this PC. WHAT then sends
`desktop_request` messages for catalogue searches, subscriptions, details and actions.
Each request has an ID. A `desktop_result` completes that request and subsequent
`desktop_states` messages carry the active subscription ID. Each installation has
its own subscriptions, in-flight requests and route lifetime. Route changes discard
old results and refresh state. An action with a lost acknowledgement is never retried
automatically.

The catalogue `search` request can include `continuous: true` with the usual
offset and limit. Integration 0.0.6 can reuse the ordered entity and registry
IDs for a matching general search for up to 30 seconds. Offset zero starts a
fresh search. The server still checks identity, filters and sharing for rows it
returns. Scrolling grants no access to an earlier state or permission. Older
servers can ignore this hint.

For a device card, `device_id` limits the results to shared entities belonging
to one Home Assistant device. Use a 32-character lowercase hexadecimal device
ID. A successful result includes the same ID as `device_filter`. The client
discards missing or mismatched filters to avoid showing an unfiltered list
from an older integration. Device searches do not reuse the scrolling index.

For an `action` or `detail` request bound by entity name alone, WHAT can send
`expected_registry_id` alongside `binding`. This is the registry ID seen when
the request was created. An empty string means the row had no registry entry.
Home Assistant checks for a mismatch on arrival and rechecks the original
identity before dispatch or detail delivery. It still resolves the name and
checks the current grants. The extra field cannot grant access or redirect
a request to a renamed entity.

Older clients can omit the field. In that case the integration can detect
changes only from receipt onward. Older integrations ignore the field. If
neither device has a registry entry, a reused name alone cannot distinguish
the two devices.

If a request reaches the limit for concurrent Desktop reads or the per-second
request limit, the integration replies with an unsuccessful `desktop_result`.
An action rejected as busy has not started. Cancellations of pending reads are
processed even while the read queue is full.

MQTT session sequence numbers are consecutive in both directions, including
keepalives. A gap ends the session. The replacement receives a fresh snapshot
and re-establishes its Desktop subscription.

When a widget changes its subscription, WHAT keeps accepting updates under the
previous ID until Home Assistant acknowledges the replacement. It retries a
timed-out subscription with backoff.

Large initial subscriptions span several frames. The first frame is a
`desktop_result` and subsequent chunks are `desktop_states` with the same ID.
The integration sends `snapshot_complete: true` on the last chunk, including
single-frame replies. WHAT retains readings between chunks. Older integrations
omit the marker and send an explicit unavailable row for revoked entities.

For readings published by this paired PC, Home Assistant can return `local_pc`
and `local_reading_id` after checking the entity registry and this PC's access.
Once a local sample is available, WHAT can send `prefer_local: true` for that
binding. Home Assistant still reports changes in identity or access. WHAT requests
remote values again if the local source stops or a widget needs HA attributes.

Desktop catalogue searches match words across the shared entity's name, entity ID,
device, area and integration. Search replies include a page of `rows`, the number
of matching entities in `total`, and the number shared with this PC before filtering
in `shared_total`. The optional request field `area` filters by a Home Assistant
area registry ID. Each reply lists up to 128 areas containing shared entities in
`areas`, as `{id, name}` pairs sorted by name. Older integrations omit both
`shared_total` and `areas`.

Home Assistant checks the grants belonging to the paired PC for every operation.
Pairings default to viewing and controlling the installation's current and future
shared entities. Each entity action must be supported by its target and allowed
by the PC's access mode and visibility settings. A home can give the PC view-only
access or a selection of control targets. Administrative presets require separate
configuration.

Subscription and state rows describe controls using the currently available entity
services, supported features and attributes. When the PC can control an entity,
`actions` provides its permitted descriptors. A view-only row has an empty
`actions` array and can include a separate `capabilities` array of display-only
descriptors. If `capabilities` is absent, clients use `actions` as the advertised
controls. The bridge validates grants, service, target and fields again at execution.
Search results omit display-only descriptors. Password helpers hide their state,
and view-only script descriptors omit the script's parameter schema.

The optional **Control all lights** grant covers enabled light entities in that
installation, including lights added after pairing. The server builds light controls
from the light’s state attributes and uses the same entity’s registry capabilities for
missing declarations. View-only rows include supported colour modes and light attributes
even with an empty `actions` list. `light.turn_on` accepts the
advertised optional `brightness_pct`, `rgb_color` or `color_temp_kelvin` fields.
RGB colour and colour temperature are mutually exclusive. The separate
`light.set_effect` descriptor lists valid effect names and invokes Home Assistant's
`light.turn_on` on the bound entity.
Entity bindings use the Home Assistant registry ID when available. A saved action
references an administrator-defined preset with fixed targets and arguments. Both
peers continue ordinary telemetry if either side lacks this optional capability.

Use compatible Windows app and integration builds. Protocol v1 is not supported.

Local WHAT API connections use TLS 1.2+ WebSockets (`wss://PC:48765/`). Home Assistant initiates connections and
pins the manually copied SHA-256 certificate fingerprint BEFORE sending the
random 256-bit token. Normal Windows profiles encrypt the token/private key with
DPAPI. No plaintext fallback is offered. Remote controls use the optional,
explicitly permitted commands_v1 extension described below.

Authenticate within five seconds:
`{"type":"auth","protocol":2,"token":"<64 hex characters>"}`.
The server sends `hello` (protocol, device_id, name, app_version), then a full snapshot.
WHAT filters numeric changes using the PC's publishing preset and per-sensor
overrides before comparing each connection's state. Events for the affected
sensor and changes in availability go through immediately. The configured
1 to 300 second interval is a heartbeat. Maximum eight clients.

Snapshot fields:
- `type: snapshot`, `protocol: 2`, `device_id`: persistent PC UUID.
- `healthy`: HWiNFO freshness only; never global PC/Windows availability.
- `hwinfo_enabled`: user source setting; false is not a HWiNFO problem.
- `windows_healthy`: background Windows collector has completed recently.
- `status`: HWiNFO state or a disabled explanation.
- `sample_time`: snapshot Unix time; `sample_age`: HWiNFO age, or -1.
- `publish_seconds`, `license`: self-reported unknown/free/pro, `sensors`: list.

Each selected reading has `id`, `source` (the module key), `group`, `name`, `unit`,
legacy integer `type`, `kind` (number/text/binary/timestamp/image), `available`, `value`,
and optional `state_class` (empty/measurement/total/total_increasing).
Reading IDs must be 1 to 512 characters in snapshots, selected IDs and delta removals.
Numbers must be finite; binary values are JSON booleans; text strings are at most 255
characters. Timestamps are ISO 8601 with a timezone. Image values are Base64 JPEG:
the PC caps the Base64 string at 96 KiB and the integration accepts up to 128 KiB.
Both sides limit each edge to 512 pixels. The integration decodes each new cover
off the event loop. Bad image data or metadata clears the previous cover and
leaves other readings intact. Missing or duplicate IDs still reject the frame. The
only image reading is `win_media_album_art`, gated by the media-title privacy option
and never mirrored into `controls.values`. Unavailable values MUST be
null. Non-numeric readings have empty units/state classes. Additional UI metadata
such as `recommended` is permitted. Limits: 8 MiB/message and 10,000 readings.
The integration rejects duplicate JSON keys, non-finite numbers and nesting
beyond 32 container levels before applying a frame. Hello capability flags must
be booleans when present.

HA creates numeric/text/timestamp sensor entities, binary_sensor entities and image
entities.
Per-reading availability is independent of HWiNFO health. An empty text value is
valid. Wrong types, invalid timestamps, NaN, duplicate IDs and identity changes
are rejected. Changing an established reading's kind/unit makes it unavailable
to avoid corrupting its history. Full snapshot payloads are complete replacements.
Unselected/missing readings become unavailable, never zero.

The `flux` source uses the standard numeric sensor stream over WHAT API and
MQTT with `state_class: measurement`. Both colour temperatures stay in kelvin
regardless of the configured Celsius or Fahrenheit preference. WHAT accepts
two-field updates as well as the additional fields sent by f.lux 4.150.

| f.lux field | Reading ID | Value on the WHAT connection |
| --- | --- | --- |
| `ct` | `flux_colour_temperature` | Colour temperature in `K` |
| `bri` | `flux_relative_brightness` | Relative brightness multiplied by 100, in `%` |
| `unitfade` (optional) | `flux_unit_fade` | Raw value from 0 to 1 with an empty unit |
| `huect` (optional) | `flux_hue_colour_temperature` | Hue colour temperature in `K` |

The optional Extended Controls module also publishes selected schedule readings
as `flux_day_target`, `flux_evening_target` and `flux_bedtime_target` in kelvin.
The optional top-level `flux` object advertises `extended_enabled`,
`control_enabled`, `available` and an `actions` list for the current connection.
When all three flags are true, an advertised action can be requested once with
`"action":"flux","args":{"operation":"warmer"}`. The PC checks the connection’s
permissions again before dispatching it. The result reports delivery to f.lux;
button presses do not establish the state of a toggle or confirm a colour change.

HWiNFO temperature readings can include the boolean `temperature_delta`. When
true, the reading measures a difference, such as the distance to TjMAX. For
example, a margin of 20 °C converts to 36 °F.

HWiNFO IDs remain three 8-digit hexadecimal components: sensor ID, instance and
reading ID. Windows IDs have win_ prefixes; volume and adapter identities use
hashes of Windows volume/interface GUIDs, never the drive letter. App diagnostics
use app_ prefixes. HA unique IDs additionally include the PC UUID. Volume IDs
survive unplugging, reinsertion and app restart; formatting a volume may give it
a new identity. Catalog metadata is retained locally without sampled values.

Reconnect receives a full snapshot. HA detects silent servers after
max(30, 3 × publish_seconds + 10) seconds and reconnects with exponential backoff
up to 30 seconds. An authenticated alternate route can interrupt a stalled
direct connection attempt. Command replies do not reset the telemetry deadline.

During a planned switch, HA keeps the working connection until the replacement
has completed activation. The normal reader handles every update after the
activation reply, including album art queued immediately behind it. If the
replacement closes while HA is retiring the old connection, HA marks the PC
offline and waits for a fresh snapshot. Other paired PCs stay connected.

HWiNFO freshness uses its poll timestamp; unchanged
values are not stale. Windows freshness uses monotonic completion age, allowing
at least 30 seconds or three collection intervals.

mDNS `_what._tcp.local.` advertises id, version=2, tls=1. Discovery is only a
hint: it never conveys credentials or silently changes a paired address/pin.
Use manual pairing or reconfiguration where multicast/DHCP changes require it.

Service Stop and port changes close existing clients. Start/Restart keep identity and credentials. Reconfigure the paired HA port after changing it.


## Optional delta_v1 extension

Clients request delta streaming with `"delta_v1": true` in auth. The server confirms it in hello.
Without confirmation, the client accepts the original full-snapshot format;
without an auth request, the server sends the original format. Protocol stays 2.

For negotiated streams the first snapshot has `sequence: 1`. Every subsequent
telemetry frame increments sequence by one. A delta has `type: "delta"`, `sequence`,
`base_sequence` equal to the preceding sequence, `sensors` containing only changed
or newly selected rows, and `removed` containing IDs no longer shared. Other
envelope fields retain their snapshot meanings; `publish_seconds` is the heartbeat.
A heartbeat can be a delta with empty sensors/removed arrays.

Clients may also offer `"metadata_delta_v1": true` in auth. Once hello confirms both
capabilities, a delta can omit unchanged `selected_sensor_ids` and `voicemeeter`.
An included field replaces its previous value, including an empty selection. A
full snapshot clears any previously shared fields it omits. Each authenticated
connection keeps its own baseline, including MQTT sessions.

Clients can independently offer `"flux_delta_v1": true` with `delta_v1`.
Once hello confirms both flags, an omitted `flux` field on a delta retains the
previous f.lux controls. A permission or availability change sends a replacement
object. Turning Extended Controls off sends a full snapshot without `flux`,
which clears the grant. Clients without this capability receive the current
object on every emitted frame while Extended Controls are on.

HA validates each frame before applying it. Missing baselines, gaps, malformed
rows, invalid removals and an accumulated catalog above 10,000 readings cause a
disconnect and a fresh authenticated connection/full snapshot. Reconnect does not
erase entity identity/history. Each client has its own last-sent baseline, so
skipping telemetry while a slow socket drains cannot corrupt its next delta.

Telemetry uses a non-restarting 50 ms batching timer. Native events bypass that
timer and have a maximum of 32 snapshots queued per client. A client exceeding
that bound is disconnected for resynchronisation; this is a state stream, not a
durable event journal. The producer-to-network event queue is also bounded. No
delivery guarantees apply across disconnects, suspension or app shutdown.
There is at most one outstanding WebSocket frame per client. A blocked client
is disconnected after 30 seconds. Frame count/bytes/delta count are logged about
once per minute while clients are receiving data; no sensor values are logged.

## Optional commands_v1 extension

Auth includes `"commands_v1": true`; hello must confirm it before commands are
sent. Older peers continue to exchange telemetry without controls. Commands
travel over the same pinned, authenticated TLS connection; no additional port
or credentials are needed.

Request example:
`{"type":"command","id":"unique-request-id","action":"volume","args":{"value":0.5}}`.
Reply: `{"type":"command_result","id":"unique-request-id","ok":true,"message":"Completed"}`.
Replies are separate from telemetry and do not advance its sequence number.

Snapshot/delta envelopes include `controls` with version 1, five boolean
`permissions` (media, power, power_plan, urls, monitor), media/audio `values`,
and `power` (installed plans, active plan GUID, supported AC/DC modes).
Media values require media permission and installation controls. Titles also
require Windows track sharing. Each saved sensor route applies to its copy in
`controls.values`. Without a saved route, the player can receive a value on
Local without a separate sensor entity. For the eight playback actions, only
an explicit `true` in the matching `win_media_can_*` flag enables the feature.
Power data requires power_plan permission. Disabling the Windows module makes
all permissions false.

Actions: volume (0..1), volume_up/down (5 percentage points), mute (boolean),
play/pause/stop/next/previous, seek (seconds), shuffle (boolean), repeat
(off/one/all), sleep/hibernate/reboot/shutdown/lock, power_plan (installed GUID),
power_mode_ac/dc (Best power efficiency/Balanced/Best performance), open_url
(HTTP/HTTPS without embedded credentials), monitor_sleep. Parameterized actions
take only args.value; other actions require an empty args object.

Commands are limited to 32 KiB, 30 per ten seconds and 4,096 unique IDs per
connection. Duplicate IDs are rejected. Only one Windows command executes at a
time; busy requests are rejected rather than queued. HA allows at most eight
pending requests and waits up to 12 seconds. Timeout/disconnection does not imply
that an action failed: commands must never be automatically replayed.

Sleep/hibernate/reboot/shutdown replies report acceptance before execution,
because the PC may disconnect. Later failures appear in local diagnostics.
Session invalidation, permission changes and expired dispatch deadlines cancel
commands that have not begun. A command already executing cannot be undone by
disconnecting. The open_url action accepts only HTTP/HTTPS. Arbitrary shell
execution requires the separate extension below.

## Voicemeeter

The optional `voicemeeter` module in a snapshot identifies the mixer edition
and version. Each paired installation receives its own permission-filtered view.
Readings selected for sharing, including meters, use the normal `sensors`
stream with source `voicemeeter`. Control discovery uses `voicemeeter.channels`
when `enabled`, `connected` and `control_enabled` are all true.

Each channel has a stable `strip_0`–`strip_7` or `bus_0`–`bus_7` ID, a display
name, `gain` in dB and a Boolean `muted` value. Its optional `controls` list
describes the additional controls available on that channel. Each descriptor
has `id`, `name`, `type` and `value`. A `switch` carries a Boolean.
A `number` also supplies `min`, `max`, `step` and optionally `unit`.
Editions and channel types can advertise different controls.

The `voicemeeter` command takes `channel`, `parameter` and `value`. Use
`gain`, `mute` or an advertised control ID as the parameter. For example,
`{"channel":"strip_0","parameter":"solo","value":true}` enables solo when
the input strip offers it. The PC checks the installation's permissions on
each command. Home Assistant displays the values reported by the mixer.

## Optional iCUE data and controls

An icue envelope contains enabled, connected, control_enabled, status and devices.
At most 64 devices each contain a bounded SDK ID/model, type, channel count, up
to 512 LEDs (numeric ID and RGB triple or null), and up to seven scalar device
properties (ID, name, value and writable flag). Selected readings may use source
icue. Update both peers before enabling this new source.

Full snapshots replace iCUE state; delta frames may omit unchanged icue data.
Missing icue in a delta retains the previous validated value. Disabling the
module sends an explicit disabled envelope with an empty device array.

Commands use the existing command/result messages and require the independent
iCUE control permission: icue_colors takes device, rgb and optional leds (omit
for all LEDs); icue_release takes device; icue_property takes device, property
and value. RGB channels and LED IDs are strictly validated, and device/LED
existence and property writability are checked again at execution. These commands
run on the SDK worker independently of Windows shell/media tasks, with no retries.

## Shell commands

`controls.shell_enabled` is an optional boolean outside the original five-key
permissions object, preserving compatibility with older integrations. It defaults
to false. `run_command` requires it and takes args.shell (powershell/pwsh/cmd/wsl),
args.command (1 to 2048 characters), args.timeout (integer seconds 1 to 300), and an
optional args.distribution for WSL. Windows shells also accept the optional
args.leave_running boolean, defaulting to false. It is not supported for WSL.
Arguments are validated on both peers.

A successful transport/execution request returns command_result with a result
object: stdout/stderr (each at most 65,536 characters after bounded UTF-8 decoding),
exit_code (unsigned Windows exit code), timed_out/cancelled/truncated (booleans).
Nonzero exit status and timeouts remain results with ok=true; startup/permission
failures use ok=false. HA waits timeout+15 seconds for a reply and never replays.
The existing telemetry stream continues independently while the command worker
is busy. By default, the Windows process tree is terminated when the command
ends. With leave_running enabled, child processes are released only after a
successful shell exit within the timeout. Failure, cancellation and timeout
still terminate them. Released processes cannot be cancelled through WHAT.
WSL uses Linux timeout with a two-second kill grace period; detached Linux
processes may survive it.

## Optional iCUE Automation metadata

The optional `icue_automation` snapshot object contains `enabled`, `connected`,
`control_enabled` booleans, `status` string (max 2000), and `controls` (max 193).
Each control has a stable `id` (`profile` or `cooling_`/`eq_`/`dpi_` plus 24 hex
characters), `name`, `device`, `confirmed`, `current` (option ID or null), and
`options` (1..256 objects with unique `id` and `name`, each max 256 characters).
Only confirmed current states may be non-null. Currently only the profile has
confirmed feedback. Optional `version` identifies the local iCUE server.
Unchanged metadata may be omitted from negotiated deltas; receivers retain it
until replaced or a fresh snapshot resets it.

Command `icue_automation` accepts exactly `{control: id, option: id}`. Windows
checks module/remote permission, active client lease and freshness, then
revalidates the option with iCUE before dispatch. There is no raw-method escape
hatch. Profile commands release this app's SDK lighting layer before switching;
other applications' layers are untouched. No write is automatically retried.

### Optional Lighting Link metadata and command

`icue_automation.lighting` contains `available` (bool), `effect` (supported type ID
or null), `parameters` (current normalized values only), and `effects` (up to ten
items with `id`, `name`, and a bounded `parameters` array of supported keys).
Speeds are integers 0..2, directions 0..3, rotations 0..1, RandomColor is boolean,
and Color1/Color2 are #RRGGBB strings. Omitted parameters are not known values.
The existing automation metadata delta baseline preserves this optional section.

`icue_lighting` arguments are one of:
- `{ "stop": true }`: stop the global override.
- `{ "effect": "RainbowWave", "parameters": { "Speed": 1, "Direction": 0 } }`
- `{ "expected_effect": "ColorWave", "parameters": { "Color1": "#204060" } }`

Parameters are optional on effect selection; the PC initializes a new effect with
explicit defaults, or preserves the current parameters when selecting the same
effect. Partial edits require `expected_effect`, checked again against fresh iCUE
state. Unknown keys, unsupported effects/parameters and out-of-range values fail.
The PC converts colours to signed packed ARGB and wraps activation in `effect`.
It releases its SDK colour overrides, verifies get-active readback and does not
retry writes. Both module enable and Automation HA permission are required.

## Keyboard/mouse commands

Optional controls.input_enabled is a boolean (absent means unsupported/disabled). The existing permissions object retains its original keys. Command action keyboard accepts exactly one of keys (1-6 supported unique key names) or text (1-1024 UTF-16 units). Command action mouse accepts integer physical desktop x/y, optional button (none/left/right/middle), and optional clicks (1/2, only with a button). Both require the independent input permission. Standard command replies and session cancellation apply; never retry automatically.

### Display editor extension

`displays.layout_editor: true` advertises whole-arrangement editing. Monitors optionally include `modes` (up to 256 `{width,height,refresh}` choices in unrotated orientation). The `display` command accepts `{operation:"apply", layout:[...], expected:[...]}`. Both arrays contain 1 to 32 active rows with `id`, `group`, integer `x/y/width/height/rotation` and optional numeric `refresh`. Rotation uses CCD values 1 to 4. `expected` must match the current Windows arrangement. The requested layout must contain one desktop group at 0,0; independent groups cannot overlap. Missing monitors, invalid geometry, changed base layouts and revoked permissions are rejected. Existing recovery rules and command leases remain in force.

### Monitor DDC/CI extension

The optional `displays.ddc_enabled`, `ddc_control_enabled` and `ddc_busy`
flags are booleans. DDC/CI writes require monitor control permission on
the PC and installation. Cloud peers, including cloud-scoped MQTT, also
require **Allow monitor control over cloud connections** on the PC.
The layout permission `control_enabled` is independent.
Missing DDC/CI permission flags deny monitor commands.

Each monitor can include a `ddc` object. `brightness` and `contrast` are
independently optional integer percentages from 0 to 100. Input selection
requires both `input` and `inputs`. The latter contains 2–32 `{value,label}`
choices. Each value is a unique integer from 1 to 255. Each label is a
nonblank printable string up to 128 characters. The current input must match
one of the advertised codes.

The existing `display` command accepts a single monitor setting over the
active WHAT API or MQTT connection. These example arguments request 20%
brightness.

```json
{"operation":"ddc","monitor":"aaaaaaaaaaaaaaaaaaaaaaaa","feature":"brightness","value":20}
```

The feature is `brightness`, `contrast` or `input`. The input command carries
the advertised numeric code. The integration waits for confirmed state and
never retries automatically, including when the input switch disconnects
the PC.

## Multiple Installations

The Windows configuration assigns each installation a stable local ID, name,
transport, enable switch and separate pairing token. Pairing credentials are
never included in telemetry. The PC device ID remains unchanged. Protocol version
stays 2.

Incoming TLS authentication selects the installation by token. Outbound API and
MQTT sessions belong to that installation. Each owns retry timers, command leases,
sequence numbers and delivery baselines on the existing network thread. Changing
identity or permissions, or deleting an installation, revokes its queued command
leases before the worker processes the change. Renaming and editing connection
settings keep the existing route alive during handover. Global policy revocations
still invalidate every affected stream.

`connection_options` describes only the receiving installation. Cleanup requests
are sent only to the chosen installation; its authenticated session must return
the preview and removal replies. Disconnecting invalidates outstanding cleanup
previews. Removal checks both the registry entry and its PC key again, so reusing
an entity name cannot add a different reading to a reviewed list. UI entity
lookups retain their installation name.

An `entity_cleanup` request carries a fresh `id`, `review_version: 2`, operation,
zero-based `page` and `disabled_only` boolean. `preview` freezes one group of
eligible registrations for 120 seconds. The default group contains only enabled
registrations. Both `preview` and `page` return status `preview`, the review
version, scope, page, full count, token and up to 100 sorted IDs. Page requests
and `remove` must match the token, origin, session and scope. Valid page requests
reset the inactivity timer. Removal rechecks the enabled state and selection.
Unversioned cleanup requests return an update message. Home Assistant's own
options flow uses a separate confirmation tied to the exact displayed review.

When the peers negotiate `ui_feedback_v1`, Home Assistant can include two optional
integers in each `ui_feedback` reply to a `ui_probe`, even when no entity IDs were
requested. `ha_enabled_entities` counts enabled entities across all platforms for
this PC's configuration entry. `ha_entity_limit` is Home Assistant's limit for
that entry. Both fields use the same authenticated session over API or MQTT.
An absent pair means capacity is unknown. At or above the limit, Home Assistant
cannot register new enabled entities. Removing stale entities through WHAT
reloads the entry to retry registration. If you free space manually, reload
the WHAT entry for that PC in Home Assistant.

Remote-only onboarding stores explicitly supplied pairing credentials and enables
the selected receiver. It creates no trusted readings until a full authenticated
hello and validated snapshot arrive. MQTT HMAC checks use that installation's token,
including when several installations share a broker and PC topic namespace.

Snapshots and deltas can include a `connections` array describing all named
installations. The network worker attaches the current report to every outgoing
reading or event frame. Each row contains only:

| Field | Meaning |
| --- | --- |
| `id` | Stable installation ID, 32 lowercase hexadecimal characters |
| `name` | User-supplied name, 1 to 80 characters |
| `type` | `api` or `mqtt` |
| `status` | `connected`, `disabled`, `stopped`, `waiting`, `connecting`, `retrying` or `error` |
| `scope` | `none`, `local`, `cloud` or `hybrid` |
| `connected_since` | UTC Unix milliseconds, or 0 while disconnected |
| `last_reply` | UTC Unix milliseconds, or 0 before the first confirmed reply |

The array has unique IDs and uses the existing 10,000-entry protocol safety limit.
Unknown row fields, invalid values and duplicate IDs reject the frame. Older peers
can omit the array. There are no addresses, usernames, credentials or raw error
messages in this report.

The integration creates one diagnostic status sensor per installation under the
PC device. Renaming keeps its entity ID. Removed installations become unavailable;
cleanup leaves diagnostic registrations and history intact. All reported states
become unavailable when the receiving Home Assistant loses contact with WHAT.

### Coordinated Transport Changes

Peers negotiate `transport_switch_v1` during authentication. Each installation
keeps its API and MQTT configurations with one selected transport. Its frames
include `connection_config`: a fresh 32-character hex `revision`, `preferred`
(`api` or `mqtt`), boolean `remote_enabled` and `mqtt_enabled`, and the PC's
`direct_host`, `direct_port` and SHA-256 `fingerprint`. This profile describes only
the receiving installation. It contains no token or broker credentials.

The integration applies this PC-authenticated configuration without reloading its
entry. A manually changed pairing or credential still triggers the normal reload.
An MQTT-paired entry learns the PC's advertised direct address and port when its
fingerprint matches the pairing. Subsequent advertisements can update the learned
endpoint after a DHCP or port change. An address entered manually takes precedence.
Leaving the direct address empty in API pairing keeps the entry remote-only.

A replacement receives one snapshot for validation and cannot issue commands or
receive the ongoing stream yet. After draining outstanding command replies, Home
Assistant sends `transport_activate` with a fresh 32-character hex `id` and the
profile `revision`. WHAT checks that the candidate matches the current selection,
revokes the old peers and their command leases, and replies with a `command_result`.
Home Assistant then adopts the candidate and saves the verified startup route.
The active reader keeps processing changes on its original deadline during
verification. Commands are never replayed.

Failed validation or a changed revision leaves the current stream active. After
30 seconds without activation, WHAT restores its previous transport selection and
reports the failure. Disabling or deleting the installation cancels the handover.
Older peers can keep their existing connection; automatic handover requires both
updated components.
