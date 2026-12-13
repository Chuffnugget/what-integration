import asyncio
import sys
import time
import types

import pytest
import test_protocol
from test_device_groups import coordinator, entity
from test_remote import IdleClient, make_coordinator, modules
from what_under_test.entity_cleanup import selection_is_fresh
from what_under_test.entity_maintenance import EntityMaintenance


@pytest.fixture
def maintenance(monkeypatch):
    c = coordinator()
    rows = [entity(name) for name in ("old", "also_old", "keep", "unavailable", "entity_cleanup")]
    removed, responses, reloaded = [], [], []
    registry = types.SimpleNamespace(async_remove=removed.append)
    module = types.ModuleType("homeassistant.helpers.entity_registry")
    module.async_get = lambda hass: registry
    module.async_entries_for_config_entry = lambda registry, entry: rows
    helpers = types.ModuleType("homeassistant.helpers")
    helpers.entity_registry = module
    errors = types.ModuleType("homeassistant.exceptions")
    errors.HomeAssistantError = RuntimeError
    for name, value in (("homeassistant.helpers", helpers),
                        ("homeassistant.helpers.entity_registry", module),
                        ("homeassistant.exceptions", errors)):
        monkeypatch.setitem(sys.modules, name, value)

    async def reply(action, result):
        responses.append((action, dict(result)))

    async def reload(entry):
        reloaded.append(entry)

    c.client = types.SimpleNamespace(command=reply)
    c.async_update_listeners = lambda *, only_context=None: None
    c.hass = types.SimpleNamespace(
        async_create_task=asyncio.create_task,
        config_entries=types.SimpleNamespace(async_reload=reload),
    )
    bridge = c.entity_maintenance = EntityMaintenance(c)
    yield types.SimpleNamespace(c=c, bridge=bridge, rows=rows, removed=removed,
                                responses=responses, reloaded=reloaded)
    bridge.stop()


def test_pc_preview_remove_and_reselection(maintenance):
    m = maintenance

    async def run():
        preview = {"id": "a" * 32, "operation": "preview"}
        m.bridge.receive(preview)
        await m.bridge.task
        assert not m.removed
        assert m.responses[-1][1]["entities"] == ["sensor.also_old", "sensor.old"]
        assert not m.bridge.can_remove  # The HA button requires its own preview.
        token = m.responses[-1][1]["token"]
        m.bridge.receive(preview)
        assert len(m.responses) == 1
        m.c.data["selected_sensor_ids"].append("old")
        m.rows.append(entity("newly_stale"))
        m.bridge.receive({"id": "b" * 32, "operation": "remove", "token": token})
        await m.bridge.task
        await asyncio.sleep(0)
        assert m.removed == ["sensor.also_old"]
        assert m.reloaded == ["entry"]
        assert m.responses[-1][1]["count"] == 1
        m.bridge.receive({"id": "c" * 32, "operation": "remove", "token": token})
        await m.bridge.task
        assert m.responses[-1][1]["status"] == "error"
        assert "expired" in m.responses[-1][1]["message"]
        assert m.removed == ["sensor.also_old"]

    asyncio.run(run())


def test_device_preview_rechecks_selection_without_expanding_review(maintenance):
    m = maintenance

    async def run():
        await m.bridge.async_device_action("preview")
        assert m.bridge.state["count"] == 2
        assert m.bridge.can_remove
        m.c.data["selected_sensor_ids"].append("old")
        m.rows.append(entity("newly_stale"))
        await m.bridge.async_device_action("remove")
        assert m.removed == ["sensor.also_old"]
        assert m.reloaded == ["entry"]
        assert not m.bridge.can_remove
        assert m.bridge.state["removed"] == 1
        assert not m.responses  # HA buttons do not need a command round trip to the PC.

    asyncio.run(run())


def test_device_zero_candidates_and_preview_expiry(maintenance):
    m = maintenance

    async def run():
        m.c.data["selected_sensor_ids"].extend(["old", "also_old"])
        await m.bridge.async_device_action("preview")
        assert m.bridge.state["status"] == "Nothing to remove"
        assert not m.bridge.can_remove
        assert not m.removed
        m.bridge._expire()
        assert m.bridge.state["status"] == "Preview expired"
        with pytest.raises(RuntimeError, match="expired"):
            await m.bridge.async_device_action("remove")
        assert not m.removed

    asyncio.run(run())


@pytest.mark.parametrize("replace", [False, True])
def test_preview_follows_neither_rename_nor_reused_id(maintenance, replace):
    m = maintenance

    async def run():
        await m.bridge.async_device_action("preview")
        m.rows[0].entity_id = "sensor.renamed"
        if replace:
            replacement = entity("old")
            replacement.id = "different_registry_row"
            m.rows.append(replacement)
        await m.bridge.async_device_action("remove")
        assert m.removed == ["sensor.also_old"]
        assert not m.bridge.can_remove
    asyncio.run(run())


@pytest.mark.parametrize("queued", [False, True])
def test_preview_and_pending_removal_expire_on_disconnect(maintenance, queued):
    m = maintenance

    async def run():
        m.bridge.receive({"id": "a" * 32, "operation": "preview"})
        await m.bridge.task
        token = m.responses[-1][1]["token"]
        request = {"id": "b" * 32, "operation": "remove", "token": token}
        if queued:
            m.bridge.receive(request)
        m.bridge.disconnect()
        if not queued:
            m.bridge.receive(request)
        await m.bridge.task
        assert not m.removed and not m.reloaded
        assert m.responses[-1][1]["status"] == ("preview" if queued else "error")
        assert m.bridge._expiry is None
    asyncio.run(run())


@pytest.mark.parametrize("cloud", [False, True])
@pytest.mark.parametrize("previous_preview", [False, True])
def test_cleanup_cannot_cross_a_suspended_route_close(modules, maintenance, cloud, previous_preview):
    _, module = modules
    m = maintenance

    async def run():
        c, _ = make_coordinator(module)
        c.entry.unique_id, c.entry.entry_id = "pc", "entry"
        c.hass = m.c.hass
        closing, release = asyncio.Event(), asyncio.Event()

        class OldClient(IdleClient):
            async def close(self):
                closing.set()
                await release.wait()
                await super().close()

        c.client = OldClient()
        c._accept(test_protocol.SNAPSHOT | m.c.data)
        bridge = c.entity_maintenance
        if previous_preview:
            await bridge.async_device_action("preview")
            assert bridge.can_remove
        updates = []
        c._listeners = {
            "cleanup": (lambda: updates.append(selection_is_fresh(c)), bridge),
            "readings": (lambda: updates.append("unrelated"), None),
        }
        candidate = IdleClient()
        candidate.transport = "mqtt"
        snapshot = test_protocol.SNAPSHOT.copy()
        if not cloud:
            snapshot.update(m.c.data)
        c._remote_queue.put_nowait((candidate, {}, snapshot, asyncio.Event()))
        c._task = asyncio.create_task(c._run())
        try:
            async with asyncio.timeout(2):
                await closing.wait()
                assert updates == [False]
                if not previous_preview:
                    assert bridge.state["status"] == "Not checked"
                assert not selection_is_fresh(c) and not bridge.can_remove
                assert not bridge.previews and bridge._expiry is None
                with pytest.raises(RuntimeError, match="fresh preview"):
                    await bridge.async_device_action("preview")
                release.set()
                while c.client is not candidate:
                    await asyncio.sleep(0)
            assert c.transport == "mqtt" and selection_is_fresh(c) == (not cloud)
            assert not bridge.can_remove
            with pytest.raises(RuntimeError):
                await bridge.async_device_action("remove")
            assert not m.removed and not m.reloaded
            if not cloud:
                await bridge.async_device_action("preview")
                assert bridge.can_remove
        finally:
            release.set()
            updates.clear()
            await c.async_stop()
            assert not updates

    asyncio.run(run())


def test_unloading_ignores_late_pc_cleanup_requests(maintenance):
    m = maintenance

    async def run():
        m.c._stopping = True
        m.bridge.stop()
        assert not selection_is_fresh(m.c)
        m.bridge.receive({"id": "a" * 32, "operation": "preview"})
        await asyncio.sleep(0)
        assert not m.responses and not m.bridge.previews and not m.removed
        assert m.bridge._expiry is None
    asyncio.run(run())


@pytest.mark.parametrize("failure", ["offline", "stale", "expired", "no_preview"])
def test_device_removal_requires_current_selection_and_review(maintenance, failure):
    m = maintenance

    async def run():
        if failure != "no_preview":
            await m.bridge.async_device_action("preview")
        if failure == "offline":
            m.c.last_update_success = False
        elif failure == "stale":
            m.c.last_snapshot_received -= 61
        elif failure == "expired":
            m.bridge.previews[m.bridge.device_preview] = (time.monotonic() - 1, {"sensor.old"})
        assert not m.bridge.can_remove
        with pytest.raises(RuntimeError):
            await m.bridge.async_device_action("remove")
        assert not m.removed

    asyncio.run(run())


def test_lost_pc_reply_is_logged_and_removal_is_not_retried(maintenance, caplog):
    m = maintenance

    async def run():
        m.bridge.receive({"id": "a" * 32, "operation": "preview"})
        await m.bridge.task
        token = m.responses[-1][1]["token"]
        reply = m.c.client.command

        async def fail(action, result):
            # The registration was removed on A, but the result never reached
            # the PC. A new session must not repeat the operation.
            assert result["status"] == "removed" and result["count"] == 2
            m.bridge.disconnect()
            m.c.client = types.SimpleNamespace(command=reply)
            raise ConnectionError("PC disconnected")

        m.c.client.command = fail
        request = {"id": "b" * 32, "operation": "remove", "token": token}
        m.bridge.receive(request)
        await m.bridge.task
        await asyncio.sleep(0)
        m.bridge.receive(request)
        assert len(m.responses) == 1
        m.bridge.receive(dict(request, id="c" * 32))
        await m.bridge.task
        assert m.responses[-1][1]["status"] == "error"
        assert "expired" in m.responses[-1][1]["message"]
        assert m.removed == ["sensor.also_old", "sensor.old"]
        assert m.reloaded == ["entry"]
        assert "Could not deliver WHAT cleanup result (removed)" in caplog.text

    asyncio.run(run())
