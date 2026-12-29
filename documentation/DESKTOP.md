# Share Home Assistant with WHAT Desktop

Pair the Windows PC with this installation and enable **WHAT Desktop** in the Windows app's Modules page. The desktop widgets use the paired WHAT API or MQTT connection. Windows does not need a Home Assistant access token.

## Choose what a PC can access

A new pairing defaults to **Control shared entities**. Pick a home and an entity in WHAT Desktop and the widget is ready to use. For example, choosing `climate.air_con` gives you the supported temperature and mode controls. The default includes current and future entities, including locks and scripts. Viewing includes state, history and supported details such as live video, camera snapshots and calendar events.

On Windows, open **WHAT Desktop > Edit > +** and browse entities from the installation you want. Filter by area or entity type, or search by name, entity ID, device, area or integration. For example, `kitchen ceiling` finds a device called *Ceiling* in the *Kitchen* area. You can also choose a widget first and use the same browser in its property editor.

Choose **View only** when pairing a display that should only show readings. To let it operate just a few devices, choose individual controls and select their entities. You can change these choices later under **Settings > Devices & services > WHAT > Configure > Shared entities** for that PC. To limit what appears in its picker, turn off **View all entities** and select what to share.

Existing pairings that have never had Desktop sharing configured use the new default. Existing sharing selections, including empty control lists, keep their previous restrictions. Windows permissions for commands that Home Assistant sends to the PC are configured separately in WHAT.

Scroll the entity list to load more results. If devices change while a batch
is loading, integration 0.0.12 lets the picker retry at the same position.
If changes continue and the picker asks you to retry, refresh the list.

## Import dashboards from Home Assistant

Starting with integration **0.0.15**, a paired PC can read a saved dashboard
directly over the existing WHAT connection. Dashboard imports default to off
for every PC, including previously paired PCs.

1. In Home Assistant, open **Settings > Devices & services > WHAT > Configure > Shared entities** for the PC.
2. Enable **View all entities** and **Allow dashboard imports**. **View only** is enough for importing.
3. In WHAT Desktop, choose the Home Assistant installation, dashboard and views to import.

Only enable this for a trusted PC. The PC receives the **whole dashboard**
before you choose which views to keep. Review hidden views, custom cards,
embedded links and free text for private data first. The integration blocks
common credential fields and signed URLs. It cannot identify every secret
inside arbitrary card text. Admin-only dashboards stay private. Importing
grants no new device controls and leaves the source dashboard unchanged.
Turning off sharing stops future imports. Existing copies stay on the PC.
Starting with integration **0.0.16**, turning off **View all entities** also
clears **Allow dashboard imports**. To share dashboards again, explicitly
enable both settings.

From integration **0.0.17**, WHAT checks that both settings were explicitly
saved. The default for browsing entities in older pairings never enables
dashboard transfer on its own. When a dashboard contains a private header,
cookie or signed URL, remove it before importing or copy only the safe cards.

Use a saved dashboard with configured views or a standalone YAML dashboard
up to 2 MiB. Generated dashboards, strategy-only layouts and YAML files that
need `!secret`, `!env_var` or `!include` are unsupported. For these dashboards,
copy the relevant cards or views manually after checking for private data.

## Dashboard visibility

Starting with integration 0.0.12, a device reporting `unavailable` can still
trigger an offline warning in WHAT Desktop. Removing its state or revoking
access clears the match. This also applies to fixed auto-entities stacks
with `show_empty: false` and literal entity IDs in the include and exclude
lists. These checks use the same sharing permissions as other widgets.

## Widget templates

Home Assistant renders WHAT Desktop's Jinja expressions over the paired API or MQTT.
Each installation supplies its own entity states and checks this PC's sharing
permissions. A title such as `Desk · {{ states('light.desk') | title }}` updates
when the light changes. In the Windows widget inspector, open **Widget templates**
to preview titles, captions, icons, colours, visibility and widget-specific fields.

State helpers take literal entity IDs. Shared attributes are available through
`state_attr()`. For instance-wide queries or time-driven expressions, create a
Home Assistant template sensor and share it with WHAT. Action argument templates
run on the target's installation when the user clicks. Home Assistant checks the
target, service, allowed fields and resulting values before executing the action.

## Automatic entity widgets

Open **WHAT Desktop > Edit > +**, select the Home Assistant installation and pick an entity. WHAT uses its domain, device class, current attributes and supported actions to build the widget. Two homes can use the same entity ID. A widget stays bound to the installation where you selected it.

A thermostat can show the measured temperature, target or target range, HVAC mode, fan, preset and swing controls. A cover can offer position and tilt. A media player can offer playback, volume, source and a seek control. Each device supplies its own choices and limits. For a sensor or a custom domain, the widget can show the available state and unit even when the device offers no recognised controls.

Weather, calendar, camera, image and to-do widgets can fetch additional details from the selected entity. A legacy group shows up to 50 members that the PC can view. To operate a member, pick it for its own widget.

A view-only PC can see what a device supports. Grant that PC control to enable its buttons and inputs. For actions involving other targets, configure a saved action with those targets in Home Assistant.

### Recorded history and statistics

Integration **0.0.14** and Windows **0.0.2-beta.36** support multiple series
in one Desktop graph. Choose the main entity, then add other readings from
the same installation. Each series requires its own view permission.
Home Assistant rechecks that permission and the entity identity when the
recorder finishes. Changing a graph never grants access to a new entity.

Raw histories cover up to 24 hours. A graph can request the state or a
public numeric attribute. For longer windows, the graph uses available
recorder statistics for a sensor, up to 366 days. Five-minute statistics
are limited to 31 days. The default request from older Desktop versions
still returns an hour of history with up to 120 points. Each request is
limited to 720 points. A maximum or minimum over a time bucket considers
the original readings before downsampling. If the history ends during
an outage, the next live reading starts a new line.

Graphs show `on` as 1 and `off` as 0 for both live and recorded readings,
including lights and fans. An explicit `state_map` takes precedence.
For raw history, a graph with a `state_map` can request up to 128 exact
state labels of up to 128 characters each. The desktop uses the same
mapping for live and recorded readings. Unmatched nonnumeric text stays
in Home Assistant. Long labels can reduce the number of returned points.

Integration **0.0.14** keeps masked historical text out of graphs even
after a helper changes mode. It also marks temperature ranges and changes
as differences so conversions use the correct scale. Statistics include
the unit Recorder used, even when the current sensor is offline. Bars
retain their recorded start and duration, including a partial first bar
and days with clock changes. When long histories are reduced to fit the
chart, a missing statistic breaks only its own line.

History and live updates have separate intervals. Sensors excluded from
Recorder can still show their current values. Restart Home Assistant
after updating the integration.

### Camera playback

Integration **0.0.10** and Windows **0.0.2-beta.18** add live video over the
local WHAT API. Restart Home Assistant after upgrading. Select a shared camera
in WHAT Desktop and choose **Live video · 24 FPS**. The **Live** badge confirms
streaming. Choose **Snapshots · 1 FPS** for less network and CPU use.

Home Assistant opens the selected entity’s MJPEG feed or decodes its RTSP
video with PyAV from Home Assistant’s Stream integration. For a Creality K2,
use a go2rtc-backed camera with an RTSP source or a working MJPEG entity.
Direct WebRTC-only sources need Home Assistant Web. No camera URL or password
is sent to the PC. Each PC can watch up to two streams per local connection.
Hiding the tile or switching homes releases the stream.

Use companion **0.0.11** and Windows **0.0.2-beta.20** or later for faster
camera switching. A replacement can wait for the previous camera to close
without taking a third reader. MJPEG images with embedded thumbnails are
supported. RTSP uses the transport selected by the camera integration
(TCP, UDP, UDP multicast or HTTP tunneling) and defaults to TCP if unset.

Companion **0.0.12** follows Generic Camera’s advanced authentication and
certificate settings for MJPEG. A bad JPEG or damaged RTSP packet can be
skipped on the existing connection. Eight seconds without a usable picture
ends the read. A standby route can change while the current connection stays
active. Revoking access still blocks queued frames, even when access is
restored before delivery. Use Windows **0.0.2-beta.21** or newer for the
matching fix when PC sensor publishing settings change.

Starting with **0.0.18**, when Home Assistant is busy, the RTSP decoder keeps
only the newest picture waiting for delivery. This helps the stream catch up
without playing a backlog of old frames. The camera, network and decoder still
limit the frame rate. A snapshot-only source still refreshes as snapshots.

Video is silent and capped at 960 × 540. If a noisy image exceeds the
220,000-byte limit, 0.0.12 tries a smaller image up to 720 × 405 and
returns to the normal size for the next picture. A picture that still
exceeds the limit is skipped. For older apps, MQTT, cloud access and
cameras without a supported source, the widget can still use snapshots
when the camera supplies them.

### Lights

In WHAT Desktop, add a **Light** widget and choose a light from the installation you want. The tile uses the selected entity’s supported colour modes to show brightness and colour controls. A light group reports capabilities for the group as a whole. You can see supported controls on a view-only PC and operate them once that PC has control permission.

## Scripts, scenes and saved actions

Pick a shared script, automation or scene to use it from a button. Create an automation
or script from a blueprint first, then share the resulting entity with the PC.

For actions supplied by devices, integrations or Home Assistant OS, use **Configure >
Add a saved action**. Choose a device action or a registered service action in Home
Assistant's action editor, give it a recognisable name and set any targets and data.
Then enable **Allow saved actions** under
**Shared entities**. The PC can run the saved action using those fixed settings.
Check the scope before saving. Some actions apply to the whole installation when the
target is empty. **Edit a saved action** keeps existing widgets bound to it.
**Remove a saved action** revokes an individual shortcut.

A setting that has no registered action can still be reached through the Home Assistant
page widget. The browser uses the user's normal Home Assistant login and permissions.
[Windows widget and profile guide](https://github.com/Chuffnugget/what-windows/blob/main/documentation/DESKTOP.md#home-assistant-widgets)
