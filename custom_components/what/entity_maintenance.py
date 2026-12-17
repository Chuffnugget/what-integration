"""Entity cleanup: preview stale entities, then remove them on request (from HA or the PC)."""
import asyncio
import logging
import time
import uuid
from dataclasses import dataclass

from .entity_cleanup import cleanup_candidates, cleanup_filter, selection_is_fresh

_LOGGER = logging.getLogger(__name__)
# The PC command envelope is limited to 32 KiB, including up to 100 ASCII IDs of 255 bytes.
_PAGE_SIZE = 100
_BATCH_SIZE = 32
_BATCH_SECONDS = 0.006
_ERRORS = {
    "cleanup_busy": "Another cleanup is in progress. Wait for it to finish before starting a new review.",
    "update_required": "Update WHAT Windows to review all pages, or use Configure → Entity cleanup in Home Assistant.",
    "fresh_selection_required": "Connect WHAT using local sharing and request a fresh preview.",
    "preview_expired": "The cleanup preview has expired. Request a new preview before removing entities.",
}


@dataclass(slots=True)
class _Review:
    origin: str
    disabled_only: bool
    identities: dict[str, tuple[str, str]]
    names: tuple[str, ...]
    deadline: float = 0


class EntityMaintenance:
    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.seen = set()
        self.previews: dict[str, _Review] = {}
        self.task = None
        self.pending_request = None
        self._session = object()
        self._removing = False
        self.state = {"status": "Not checked", "count": None, "entities": []}
        self._expiry = None

    def _clear_previews(self):
        self.previews.clear()
        if self._expiry:
            self._expiry.cancel()
            self._expiry = None

    def _notify(self):
        if not getattr(self.coordinator, "_stopping", False):
            self.coordinator.async_update_listeners(only_context=self)

    def _expire(self):
        self._clear_previews()
        self.state = {"status": "Preview expired", "count": None, "entities": []}
        self._notify()

    def _review(self, token, origin):
        review = self.previews.get(token) if isinstance(token, str) else None
        if review is None or review.origin != origin or review.deadline <= time.monotonic():
            raise ValueError("preview_expired")
        if not selection_is_fresh(self.coordinator):
            raise ValueError("fresh_selection_required")
        return review

    def _renew(self, token, review):
        # A long review may need many pages. Extend only a valid, actively
        # navigated review, without changing the list or its approval token.
        if self._expiry:
            self._expiry.cancel()
        review.deadline = time.monotonic() + 120
        self.previews[token] = review
        self._expiry = asyncio.get_running_loop().call_later(120, self._expire)

    def continue_device_review(self, token):
        try:
            review = self._review(token, "ha")
        except ValueError:
            return False
        self._renew(token, review)
        return True

    async def _execute(self, operation, token, *, origin, disabled_only=False, page=0):
        from homeassistant.helpers import entity_registry as er

        if self._removing:
            raise ValueError("cleanup_busy")
        if operation not in {"preview", "page", "remove"}:
            raise ValueError("preview_expired")
        if operation != "preview":
            review = self._review(token, origin)
            if origin == "pc" and disabled_only != review.disabled_only:
                raise ValueError("preview_expired")
            disabled_only = review.disabled_only
        if operation == "page":
            if type(page) is not int or page < 0 or page * _PAGE_SIZE >= len(review.names):
                raise ValueError("preview_expired")
            self._renew(token, review)
            return self._result(review, token, page)

        if not selection_is_fresh(self.coordinator):
            raise ValueError("fresh_selection_required")
        registry = er.async_get(self.coordinator.hass)
        entries = list(er.async_entries_for_config_entry(registry, self.coordinator.entry.entry_id))
        eligible = set(cleanup_candidates(self.coordinator, entries))
        # A changed enabled state, reused ID or reselected sensor leaves the reviewed set.
        current = {entry.entity_id: (entry.id, entry.unique_id) for entry in entries
                   if entry.entity_id in eligible and (entry.disabled_by is not None) == disabled_only}
        if operation == "preview":
            self._clear_previews()
            token = uuid.uuid4().hex
            review = _Review(origin, disabled_only, current, tuple(sorted(current)))
            self._renew(token, review)
            # Keep the diagnostic lightweight. Neither approval nor paging reads its sample.
            self.state = {"status": "Review required" if current else "Nothing to remove",
                          "count": len(current), "entities": list(review.names[:20]),
                          "disabled_only": disabled_only,
                          "review": "Open Configure → Entity cleanup to review all IDs and choose what to remove."}
            return self._result(review, token, 0)

        remove = [name for name in review.names if current.get(name) == review.identities[name]]
        # Consume the approval before yielding. No new review or second removal
        # can overlap this operation, even from another options flow.
        self._clear_previews()
        return await self._remove(registry, review, remove)

    def _schedule_reload(self):
        if not getattr(self.coordinator, "_stopping", False):
            hass = self.coordinator.hass
            hass.async_create_task(hass.config_entries.async_reload(self.coordinator.entry.entry_id))

    async def _remove(self, registry, review, names):
        """Yield between short runs of synchronous HA registry callbacks."""
        self._removing = True
        session = self._session
        removed = index = 0
        finished = False
        try:
            while index < len(names):
                if (session is not self._session or review.deadline <= time.monotonic()
                        or not selection_is_fresh(self.coordinator)):
                    break
                # A route, selection, enabled flag or registry ID may change
                # during a yield. Only shrink the already approved set.
                eligible = cleanup_filter(self.coordinator)
                stop = min(index + _BATCH_SIZE, len(names))
                until = time.monotonic() + _BATCH_SECONDS
                while index < stop:
                    name = names[index]
                    index += 1
                    entry = registry.async_get(name)
                    if (entry is not None and entry.entity_id == name
                            and (entry.id, entry.unique_id) == review.identities[name]
                            and (entry.disabled_by is not None) == review.disabled_only and eligible(entry)):
                        try:
                            registry.async_remove(name)
                        except Exception:
                            # A registry listener can fail after the row was removed.
                            if registry.async_get(name) is None:
                                removed += 1
                            raise
                        removed += 1
                    if time.monotonic() >= until:
                        break
                if index < len(names):
                    await asyncio.sleep(0.001)
            else:
                finished = True
        except asyncio.CancelledError:
            # No caller remains to reconcile a partial operation.
            if removed:
                self._schedule_reload()
            raise
        except Exception:
            _LOGGER.exception("WHAT cleanup interrupted after %d removals", removed)
        finally:
            self._removing = False
            self.state = {"status": "Removed" if finished else "Cleanup interrupted",
                          "count": 0, "entities": [], "removed": removed}
        if not finished:
            return {"status": "error", "count": removed,
                    "message": f"Cleanup stopped after {removed} removals. Review the remaining entities again."}
        return {"status": "removed", "count": removed}

    @staticmethod
    def _result(review, token, page):
        result = {"status": "preview", "token": token, "count": len(review.names)}
        if review.origin == "pc":
            start = page * _PAGE_SIZE
            result.update(review_version=2, page=page, disabled_only=review.disabled_only,
                          entities=list(review.names[start:start + _PAGE_SIZE]))
        else:
            result["entities"] = list(review.names)
        return result

    async def async_device_action(self, operation, *, token=None, disabled_only=False):
        """HA options flows must submit their own token, never the current diagnostic."""
        from homeassistant.exceptions import HomeAssistantError

        try:
            result = await self._execute(operation, token, origin="ha", disabled_only=disabled_only)
        except ValueError as err:
            # Reject an old tab without invalidating the newer tab's review.
            raise HomeAssistantError(_ERRORS.get(str(err), "Cleanup could not be completed.")) from err
        self._notify()
        if operation == "remove" and result["count"] and not getattr(self.coordinator, "_stopping", False):
            await self.coordinator.hass.config_entries.async_reload(self.coordinator.entry.entry_id)
        return result

    def receive(self, request):
        if getattr(self.coordinator, "_stopping", False) or not isinstance(request, dict):
            return
        identifier = request.get("id")
        if (not isinstance(identifier, str) or len(identifier) != 32
                or any(c not in "0123456789abcdef" for c in identifier)
                or identifier in self.seen or request.get("operation") not in {"preview", "page", "remove"}):
            return
        if self.task and not self.task.done():
            self.pending_request = dict(request)
            return
        if len(self.seen) >= 128:
            self.seen.clear()
        self.seen.add(identifier)
        self.task = self.coordinator.hass.async_create_task(self._run(dict(request), self._session))
        self.task.add_done_callback(self._finished)

    def _finished(self, task):
        if task.cancelled():
            return
        if error := task.exception():
            _LOGGER.error("WHAT cleanup task failed", exc_info=(type(error), error, error.__traceback__))
        request, self.pending_request = self.pending_request, None
        if request:
            self.receive(request)

    def disconnect(self):
        """Never carry a PC request or review token across authenticated sessions."""
        self._session = object()
        self.pending_request = None
        if self.previews:
            self._expire()
        elif self.coordinator.last_update_success and "selected_sensor_ids" in (self.coordinator.data or {}):
            # The Preview button becomes unavailable even without a review to expire.
            self._notify()

    def stop(self):
        self._session = object()
        self.pending_request = None
        if self.task and not self.task.done():
            self.task.cancel()
        self._clear_previews()

    async def _run(self, request, session):
        if session is not self._session or getattr(self.coordinator, "_stopping", False):
            return
        result = {"request_id": request["id"], "status": "error", "count": 0}
        try:
            if request.get("review_version") != 2 or not isinstance(request.get("disabled_only"), bool):
                raise ValueError("update_required")
            result.update(await self._execute(request["operation"], request.get("token"), origin="pc",
                                              disabled_only=request["disabled_only"], page=request.get("page", 0)))
        except ValueError as err:
            result["message"] = _ERRORS.get(str(err), "Cleanup could not be completed.")
        except Exception:
            result["message"] = "Cleanup failed. Check Home Assistant logs before trying again."
            _LOGGER.exception("WHAT entity cleanup failed")
        try:
            self._notify()
            if session is self._session:
                await self.coordinator.client.command("entity_cleanup_result", result)
        except Exception as err:
            # The API and MQTT adapters raise different delivery errors.
            _LOGGER.warning("Could not deliver WHAT cleanup result (%s): %s", result["status"], err)
        finally:
            # Delivery never controls registry reconciliation. Do not replay the removal.
            if request["operation"] == "remove" and result["count"]:
                self._schedule_reload()
