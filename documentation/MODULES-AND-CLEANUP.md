# WHAT devices and entity cleanup

Each PC has a parent device, such as `WHAT · Office PC`, for connection diagnostics.
Readings and controls belong to module devices such as `WHAT · Office PC · HWiNFO`
and `WHAT · Office PC · BEACN`. Physical iCUE devices have their own entries.
HWiNFO readings share one module device.

Existing entity IDs, unique IDs and custom names are retained. Names for newly
created entities include WHAT, the PC and the module.

## Remove unshared entities

1. Open **Settings > Devices & services > WHAT** and select **Configure** for the PC.
2. Choose **Entity cleanup**. Leave the disabled-only option off to free enabled
   slots. Turn it on for a separate review of disabled entries.
3. Review the IDs. Use the page number and **Show the requested page** to jump
   through a long list. Check whether dashboards or automations still use them.
4. Continue to confirmation, check the PC and total across all pages, then
   explicitly select removal. A new preview, disconnect or two minutes of
   inactivity invalidates the previous approval. Navigating pages keeps the
   same review active without adding newly eligible entries.

The parent PC's **Preview Entity Cleanup** button updates a diagnostic with
the count and a sample of up to 20 IDs. It cannot approve removal. The old
**Remove Previewed Entities** button has been retired. Its old registration
appears in the review on upgraded installations. The Windows app also
supports cleanup under **Settings > Home Assistant Entities** when both ends
support paged reviews.

Cleanup removes unselected sensor and binary-sensor registrations. It also removes
the six unsupported BEACN Aux controls when WHAT explicitly identifies them as
obsolete. It keeps supported controls, diagnostics, currently received readings
and selected sensors, including temporarily unavailable readings and disabled
modules. Removed entities lose their custom names and settings; recorder history
is not erased.

The PC must be connected locally and provide a fresh, complete selection list.
Cloud connections omit this list. Cleanup is blocked if the PC is disconnected,
the list is stale, or the app does not supply it. Confirmation checks the selection
again and cannot remove more entities than the preview listed.

On a quiet PC, WHAT allows time for the configured heartbeat and ten seconds
for delivery, with a minimum freshness window of one minute. The review still
expires after two minutes of inactivity.

Large cleanups run in short batches so Home Assistant can keep responding.
Between batches WHAT checks the connection and sensor selection again. If the
connection changes or the selection goes stale, cleanup stops. Entries already
removed stay removed. Start a fresh review for the remaining entries.

The integration reloads after removal, including a partial cleanup. Selecting
a removed sensor again lets it be discovered again. Installation does not run
cleanup automatically.

## PC diagnostics

The parent device also shows connection uptime, active transport, remote-access
permission and availability counts. Uptime resets on disconnection or integration
reload; changing transport alone does not reset it. Remote-access permission
shows what WHAT allows, not whether the PC is reachable over the Internet.

The downloadable diagnostics report lists which direct, remote and MQTT
routes are enabled, the effective Desktop access mode and whether Desktop
can view all entities or import dashboards. It omits selected entity IDs and the dashboards
themselves. After a snapshot arrives the report also shows supported Windows
permissions, including announcements, and a summary of each module.
