import asyncio
import json
import sys
import time
import types

import aiohttp
import pytest
import test_protocol
from test_device_groups import coordinator, entity
from test_remote import IdleClient, make_coordinator, modules
from what_under_test.entity_cleanup import selection_is_fresh
from what_under_test.entity_maintenance import EntityMaintenance


PC = {"review_version": 2, "disabled_only": False}


@pytest.fixture
def maintenance(monkeypatch):
    c = coordinator()
    rows = [entity(name) for name in ("old", "also_old", "keep", "unavailable", "entity_cleanup")]
    removed, responses, reloaded = [], [], []
    registry = types.SimpleNamespace(
        async_get=lambda name: next((row for row in rows if row.entity_id == name), None),
        async_remove=removed.append,
    )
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
    yield types.SimpleNamespace(c=c, bridge=bridge, rows=rows, registry=registry, removed=removed,
                                responses=responses, reloaded=reloaded)
    bridge.stop()


def test_pc_preview_remove_and_reselection(maintenance):
    m = maintenance

    async def run():
        preview = {**PC, "id": "a" * 32, "operation": "preview"}
        m.bridge.receive(preview)
        await m.bridge.task
        assert not m.removed
        assert m.responses[-1][1]["entities"] == ["sensor.also_old", "sensor.old"]
        with pytest.raises(RuntimeError, match="expired"):
            await m.bridge.async_device_action("remove", token=m.responses[-1][1]["token"])
        assert not m.removed
        token = m.responses[-1][1]["token"]
        m.bridge.receive(preview)
        assert len(m.responses) == 1
        m.c.data["selected_sensor_ids"].append("old")
        m.rows.append(entity("newly_stale"))
        m.bridge.receive({**PC, "id": "b" * 32, "operation": "remove", "token": token})
        await m.bridge.task
        await asyncio.sleep(0)
        assert m.removed == ["sensor.also_old"]
        assert m.reloaded == ["entry"]
        assert m.responses[-1][1]["count"] == 1
        m.bridge.receive({**PC, "id": "c" * 32, "operation": "remove", "token": token})
        await m.bridge.task
        assert m.responses[-1][1]["status"] == "error"
        assert "expired" in m.responses[-1][1]["message"]
        assert m.removed == ["sensor.also_old"]

    asyncio.run(run())


def test_device_preview_rechecks_selection_without_expanding_review(maintenance):
    m = maintenance

    async def run():
        preview = await m.bridge.async_device_action("preview")
        assert m.bridge.state["count"] == 2
        assert preview["count"] == 2
        m.c.data["selected_sensor_ids"].append("old")
        m.rows.append(entity("newly_stale"))
        await m.bridge.async_device_action("remove", token=preview["token"])
        assert m.removed == ["sensor.also_old"]
        assert m.reloaded == ["entry"]
        assert not m.bridge.previews
        assert m.bridge.state["removed"] == 1
        assert not m.responses  # HA options do not need a command round trip to the PC.

    asyncio.run(run())


def test_device_zero_candidates_and_preview_expiry(maintenance):
    m = maintenance

    async def run():
        m.c.data["selected_sensor_ids"].extend(["old", "also_old"])
        preview = await m.bridge.async_device_action("preview")
        assert m.bridge.state["status"] == "Nothing to remove"
        assert preview["count"] == 0
        assert not m.removed
        m.bridge._expire()
        assert m.bridge.state["status"] == "Preview expired"
        with pytest.raises(RuntimeError, match="expired"):
            await m.bridge.async_device_action("remove", token=preview["token"])
        assert not m.removed

    asyncio.run(run())


@pytest.mark.parametrize("replace", [False, True])
def test_preview_follows_neither_rename_nor_reused_id(maintenance, replace):
    m = maintenance

    async def run():
        preview = await m.bridge.async_device_action("preview")
        m.rows[0].entity_id = "sensor.renamed"
        if replace:
            replacement = entity("old")
            replacement.id = "different_registry_row"
            m.rows.append(replacement)
        await m.bridge.async_device_action("remove", token=preview["token"])
        assert m.removed == ["sensor.also_old"]
        assert not m.bridge.previews
    asyncio.run(run())


@pytest.mark.parametrize("queued", [False, True])
def test_preview_and_pending_removal_expire_on_disconnect(maintenance, queued):
    m = maintenance

    async def run():
        m.bridge.receive({**PC, "id": "a" * 32, "operation": "preview"})
        await m.bridge.task
        token = m.responses[-1][1]["token"]
        request = {**PC, "id": "b" * 32, "operation": "remove", "token": token}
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
        preview = {"token": None}
        if previous_preview:
            preview = await bridge.async_device_action("preview")
            assert preview["count"] == 2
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
                assert not selection_is_fresh(c) and not bridge.previews
                assert not bridge.previews and bridge._expiry is None
                with pytest.raises(RuntimeError, match="fresh preview"):
                    await bridge.async_device_action("preview")
                release.set()
                while c.client is not candidate:
                    await asyncio.sleep(0)
            assert c.transport == "mqtt" and selection_is_fresh(c) == (not cloud)
            assert not bridge.previews
            with pytest.raises(RuntimeError):
                await bridge.async_device_action("remove", token=preview["token"])
            assert not m.removed and not m.reloaded
            if not cloud:
                refreshed = await bridge.async_device_action("preview")
                assert refreshed["count"] == 2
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
        m.bridge.receive({**PC, "id": "a" * 32, "operation": "preview"})
        await asyncio.sleep(0)
        assert not m.responses and not m.bridge.previews and not m.removed
        assert m.bridge._expiry is None
    asyncio.run(run())


@pytest.mark.parametrize("failure", ["offline", "stale", "expired", "no_preview"])
def test_device_removal_requires_current_selection_and_review(maintenance, failure):
    m = maintenance

    async def run():
        preview = {"token": None}
        if failure != "no_preview":
            preview = await m.bridge.async_device_action("preview")
        if failure == "offline":
            m.c.last_update_success = False
        elif failure == "stale":
            m.c.last_snapshot_received -= 61
        elif failure == "expired":
            token = preview["token"]
            m.bridge.previews[token].deadline = time.monotonic() - 1
        with pytest.raises(RuntimeError):
            await m.bridge.async_device_action("remove", token=preview["token"])
        assert not m.removed

    asyncio.run(run())


@pytest.mark.parametrize("error", [ConnectionError, aiohttp.ClientError, RuntimeError])
def test_lost_pc_reply_is_logged_and_removal_is_not_retried(maintenance, caplog, error):
    m = maintenance

    async def run():
        m.bridge.receive({**PC, "id": "a" * 32, "operation": "preview"})
        await m.bridge.task
        token = m.responses[-1][1]["token"]
        reply = m.c.client.command

        async def fail(action, result):
            # The registration was removed on A, but the result never reached
            # the PC. A new session must not repeat the operation.
            assert result["status"] == "removed" and result["count"] == 2
            m.bridge.disconnect()
            m.c.client = types.SimpleNamespace(command=reply)
            raise error("PC disconnected")

        m.c.client.command = fail
        request = {**PC, "id": "b" * 32, "operation": "remove", "token": token}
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


def test_replaced_review_neither_removes_nor_cancels_newer_entities(maintenance):
    m = maintenance

    async def run():
        first = await m.bridge.async_device_action("preview")
        m.c.data["selected_sensor_ids"].extend(["old", "also_old"])
        m.rows.append(entity("different"))
        second = await m.bridge.async_device_action("preview")
        for stale in (None, first["token"]):
            with pytest.raises(RuntimeError, match="expired"):
                await m.bridge.async_device_action("remove", token=stale)
        assert not m.removed and not m.reloaded
        await m.bridge.async_device_action("remove", token=second["token"])
        assert m.removed == ["sensor.different"] and m.reloaded == ["entry"]

    asyncio.run(run())


@pytest.mark.parametrize("count", [0, 1, 20, 21, 100, 101, 7716])
def test_pc_pages_cover_every_id_and_skip_disabled_entries(maintenance, count):
    m = maintenance
    m.rows[:] = [entity(f"old_{i:04d}") for i in range(count)]
    expected = [row.entity_id for row in m.rows]
    m.rows.append(entity("hidden"))
    m.rows[-1].disabled_by = "user"

    async def run():
        async def send(index, operation, **fields):
            m.bridge.receive({**PC, "id": f"{index:032x}", "operation": operation, **fields})
            await m.bridge.task
            return m.responses[-1][1]

        first = await send(0, "preview")
        assert first["count"] == count and first["review_version"] == 2
        assert first["disabled_only"] is False
        token = first["token"]
        names = []
        for page in range(max(1, (count + 99) // 100)):
            part = first if page == 0 else await send(page, "page", token=token, page=page)
            assert part["page"] == page and part["count"] == count and part["token"] == token
            assert len(part["entities"]) <= 100 and len(json.dumps(part)) < 32000
            names.extend(part["entities"])
        assert names == expected
        assert (await send(100, "page", token=token, page=-1))["status"] == "error"
        assert (await send(101, "remove", token=token, disabled_only=True))["status"] == "error"
        assert not m.removed
        if count:
            m.rows[0].disabled_by = "user"
        result = await send(102, "remove", token=token)
        await asyncio.sleep(0)
        assert result["count"] == len(expected[1:])
        assert m.removed == expected[1:]
        assert m.reloaded == (["entry"] if count > 1 else [])

    asyncio.run(run())


def test_pc_disabled_review_does_not_touch_newly_enabled_entities(maintenance):
    m = maintenance
    m.rows[0].disabled_by = "user"
    m.rows[1].disabled_by = "integration"

    async def run():
        request = {**PC, "disabled_only": True, "operation": "preview", "id": "a" * 32}
        m.bridge.receive(request)
        await m.bridge.task
        reviewed = m.responses[-1][1]
        assert reviewed["disabled_only"] and reviewed["entities"] == ["sensor.also_old", "sensor.old"]
        m.rows[0].disabled_by = None
        m.bridge.receive(dict(request, id="b" * 32, operation="remove", token=reviewed["token"]))
        await m.bridge.task
        assert m.removed == ["sensor.also_old"]

    asyncio.run(run())


@pytest.mark.parametrize("origin", ["ha", "pc"])
def test_active_navigation_renews_only_the_same_unexpired_list(maintenance, origin):
    m = maintenance
    m.rows.extend(entity(f"fixture_{i}") for i in range(111))

    async def run():
        preview = await m.bridge._execute("preview", None, origin=origin)
        token = preview["token"]
        review = m.bridge.previews[token]
        review.deadline = time.monotonic() + 5
        m.rows.append(entity("newly_stale"))
        if origin == "pc":
            page = await m.bridge._execute("page", token, origin=origin, page=1)
            assert page["token"] == token and page["count"] == preview["count"]
        else:
            assert m.bridge.continue_device_review(token)
        assert review.deadline > time.monotonic() + 110
        assert "sensor.newly_stale" not in review.names
        review.deadline = time.monotonic() - 1
        if origin == "pc":
            with pytest.raises(ValueError, match="preview_expired"):
                await m.bridge._execute("page", token, origin=origin, page=0)
        else:
            assert not m.bridge.continue_device_review(token)
        assert review.deadline < time.monotonic() and not m.removed

    asyncio.run(run())


def test_unpaged_client_cannot_authorize_hidden_removals(maintenance):
    m = maintenance

    async def run():
        m.bridge.receive({"id": "a" * 32, "operation": "preview"})
        await m.bridge.task
        assert m.responses[-1][1]["status"] == "error"
        assert "Update WHAT" in m.responses[-1][1]["message"]
        assert not m.bridge.previews and not m.removed

    asyncio.run(run())


def test_quiet_long_heartbeat_keeps_live_review_without_extending_consent(maintenance):
    m = maintenance
    m.c.client.ws = types.SimpleNamespace(closed=False)
    m.c.data["publish_seconds"] = 300

    async def run():
        token = (await m.bridge.async_device_action("preview"))["token"]
        review = m.bridge.previews[token]
        m.c.last_snapshot_received -= 61
        review.deadline -= 61
        assert m.bridge.continue_device_review(token)
        assert 119 < review.deadline - time.monotonic() <= 120
        m.c.last_snapshot_received = time.monotonic() - 305
        result = await m.bridge.async_device_action("remove", token=token)
        assert result == {"status": "removed", "count": 2}

    asyncio.run(run())


@pytest.mark.parametrize(("heartbeat", "age", "closed"), [
    (5, 61, False), (300, 311, False), (301, 70, False), (300, 1, True),
])
def test_long_heartbeat_never_renews_stale_or_closed_stream(maintenance, heartbeat, age, closed):
    m = maintenance
    m.c.client.ws = types.SimpleNamespace(closed=False)
    m.c.data["publish_seconds"] = heartbeat

    async def run():
        token = (await m.bridge.async_device_action("preview"))["token"]
        m.c.last_snapshot_received -= age
        m.c.client.ws.closed = closed
        assert not m.bridge.continue_device_review(token)
        with pytest.raises(RuntimeError, match="fresh preview"):
            await m.bridge.async_device_action("remove", token=token)
        assert not m.removed and not m.reloaded

    asyncio.run(run())


def test_yielding_removal_rechecks_each_registry_identity_and_live_selection(maintenance):
    m = maintenance
    m.rows[:] = [entity(f"old_{i:03}") for i in range(128)]
    expected = [row.entity_id for row in m.rows[:-5]]

    async def run():
        token = (await m.bridge.async_device_action("preview"))["token"]
        task = asyncio.create_task(m.bridge.async_device_action("remove", token=token))
        await asyncio.sleep(0)
        assert 0 < len(m.removed) < len(expected)
        with pytest.raises(RuntimeError, match="in progress"):
            await m.bridge.async_device_action("preview")
        with pytest.raises(RuntimeError, match="in progress"):
            await m.bridge.async_device_action("remove", token=token)
        m.rows[-1].disabled_by = "user"
        m.rows[-2].id = "replacement"
        m.rows[-3].config_entry_id = "another_pc"
        m.c.data["selected_sensor_ids"].append("old_124")
        m.c.readings = {"old_123": {}}
        m.rows.append(entity("added_later"))
        assert await task == {"status": "removed", "count": len(expected)}
        assert m.removed == expected
        assert m.reloaded == ["entry"]

    asyncio.run(run())


@pytest.mark.parametrize("change", ["disconnect", "stale", "cancel", "stop"])
def test_interrupted_cleanup_never_replays_or_replies_on_replacement_session(maintenance, change):
    m = maintenance
    m.rows[:] = [entity(f"old_{i:03}") for i in range(128)]

    async def run():
        m.bridge.receive({**PC, "id": "a" * 32, "operation": "preview"})
        await m.bridge.task
        token = m.responses[-1][1]["token"]
        m.bridge.receive({**PC, "id": "b" * 32, "operation": "remove", "token": token})
        await asyncio.sleep(0)
        partial = list(m.removed)
        assert 0 < len(partial) < len(m.rows)
        if change == "stale":
            m.c.last_snapshot_received -= 61
        elif change == "disconnect":
            m.bridge.disconnect()
        elif change == "stop":
            m.c._stopping = True
            m.bridge.stop()
        else:
            m.bridge.task.cancel()
        await asyncio.gather(m.bridge.task, return_exceptions=True)
        await asyncio.sleep(0)
        assert m.removed == partial
        assert not m.bridge.previews
        assert m.bridge.state["removed"] == len(partial)
        assert m.reloaded == ([] if change == "stop" else ["entry"])
        if change == "stale":
            assert m.responses[-1][1]["status"] == "error"
            assert m.responses[-1][1]["count"] == len(partial)
        else:
            assert len(m.responses) == 1

    asyncio.run(run())


def test_partial_registry_failure_reports_actual_count_and_reloads(maintenance):
    m = maintenance

    def remove(name):
        m.removed.append(name)
        m.rows.remove(m.registry.async_get(name))
        if len(m.removed) == 2:
            raise RuntimeError("Registry listener failed after deletion")

    m.registry.async_remove = remove
    m.rows.append(entity("third"))

    async def run():
        token = (await m.bridge.async_device_action("preview"))["token"]
        result = await m.bridge.async_device_action("remove", token=token)
        assert result["status"] == "error" and result["count"] == 2
        assert m.registry.async_get("sensor.third") is not None
        assert m.reloaded == ["entry"]
        with pytest.raises(RuntimeError, match="expired"):
            await m.bridge.async_device_action("remove", token=token)
        assert len(m.removed) == 2

    asyncio.run(run())
