"""Register shared PC readings without blocking Home Assistant on a large catalogue."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from time import monotonic

from homeassistant.core import callback


# HA can run registry work synchronously inside async_add_entities. Limit both
# the first call and subsequent batches, adapting to the cost on this host.
_BATCH_LIMIT = 16
_TARGET_SECONDS = 0.008


@callback
def setup_readings(entry, async_add_entities, factory, *, binary=False, exclude=()):
    """Discover readings for one platform of one PC, using current data at delivery."""
    coordinator = entry.runtime_data
    known = set()
    pending = OrderedDict()
    worker = None
    size = 4

    def matches(identifier, row):
        # Image readings are served by the dedicated album-art image entity;
        # a Base64 blob must never become a sensor state on either platform.
        return (row is not None and identifier not in exclude and row["kind"] != "image"
                and (row["kind"] == "binary") == binary)

    def register_batch(count):
        nonlocal size
        start = monotonic()
        entities = []
        for _ in range(min(count, len(pending))):
            identifier, _ = pending.popitem(last=False)
            # A delta or a transport handover can replace/remove a queued row.
            row = coordinator.readings.get(identifier)
            if matches(identifier, row):
                entities.append(factory(coordinator, identifier, row))
                known.add(identifier)
        if entities:
            async_add_entities(entities)
            elapsed = monotonic() - start
            if elapsed > _TARGET_SECONDS:
                size = max(1, int(len(entities) * _TARGET_SECONDS / elapsed))
            elif elapsed < _TARGET_SECONDS / 2:
                size = min(_BATCH_LIMIT, size + 1)

    async def drain():
        nonlocal worker
        try:
            while pending:
                # A short timer lets socket callbacks and registry events run
                # before the next batch, even with a continually busy PC.
                await asyncio.sleep(0.001)
                if coordinator._stopping:
                    return
                register_batch(size)
        finally:
            worker = None

    @callback
    def discover(initial=False):
        nonlocal worker
        candidates = coordinator.readings if initial else coordinator.added_ids
        for identifier in candidates:
            if identifier not in known and matches(identifier, coordinator.readings.get(identifier)):
                pending[identifier] = None
        if worker is not None or not pending:
            return
        if len(pending) <= _BATCH_LIMIT:
            register_batch(len(pending))
        else:
            worker = coordinator.hass.async_create_task(drain())

    @callback
    def stop():
        pending.clear()
        if worker is not None:
            worker.cancel()

    entry.async_on_unload(coordinator.async_add_listener(discover))
    entry.async_on_unload(stop)
    discover(initial=True)
