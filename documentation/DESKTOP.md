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
