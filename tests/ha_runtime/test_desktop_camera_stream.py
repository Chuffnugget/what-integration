"""Continuous Desktop camera feeds, using test patterns and no live HA cameras."""
import asyncio
from contextlib import aclosing, nullcontext
from io import BytesIO
from random import Random
import sys
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image
import pytest

from custom_components.what import desktop_camera as video

pytestmark = pytest.mark.asyncio
LOOKUP = "homeassistant.components.camera.get_camera_from_entity_id"
ENTITY = "camera.printer"


def _frame(colour, width=32, height=16):
    output = BytesIO()
    Image.new("RGB", (width, height), colour).save(
        output, "JPEG", comment=b"private-recording-location"
    )
    return output.getvalue()


def _pixel(frame):
    assert frame.startswith(b"\xff\xd8") and frame.endswith(b"\xff\xd9")
    assert len(frame) <= 220_000 and b"private-recording-location" not in frame
    with Image.open(BytesIO(frame)) as image:
        assert image.width <= 960 and image.height <= 540
        return image.getpixel((0, 0))


@pytest.mark.parametrize("segment", [b"\xff\xe1", b"\xff\xfe"])
@pytest.mark.parametrize("size", ["valid", "thumbnail", "next", "omitted", "malformed", "huge", "raw"])
async def test_outer_jpeg_survives_thumbnails_and_incorrect_part_sizes(segment, size):
    thumbnail = _frame("red", 32, 32)
    picture = _frame("blue", 640, 480)
    outer = picture[:2] + segment + (len(thumbnail) + 2).to_bytes(2, "big") + thumbnail + picture[2:]
    second = _frame("yellow")
    last = b"\r\n--cam\r\nContent-Type: image/jpeg\r\n\r\n" + second
    lengths = {
        "valid": len(outer),
        "thumbnail": 6 + len(thumbnail),
        "next": len(outer) + len(last),
        "malformed": "broken",
        "huge": "9" * 5000,
    }
    header = b"--cam\r\nContent-Type: image/jpeg\r\n"
    if size in lengths:
        header += f"cOnTeNt-LeNgTh: {lengths[size]}\r\n".encode()
    payload = outer + second if size == "raw" else header + b"\r\n" + outer + last

    async def chunks(block):
        # Force splits in the MIME headers, markers, segment sizes and scan data.
        for pos in range(0, len(payload), block):
            yield payload[pos:pos + block]

    for block in (1, 113, len(payload)):
        received = []
        content = SimpleNamespace(iter_chunked=lambda _: chunks(block))
        await video._read_frames(content, size != "raw", received.append)
        assert received == [outer, second]
    assert _pixel(video._scale_mjpeg(received[0]))[2] > 240


async def test_raw_stream_resynchronizes_after_partial_image():
    picture = _frame("blue")

    async def chunks(_):
        yield b"\xff\xd8partial scan\xff"
        yield picture

    received = []
    await video._read_frames(SimpleNamespace(iter_chunked=chunks), False, received.append)
    assert received == [picture]


async def test_invalid_segment_cannot_bypass_frame_limit():
    async def chunks(_):
        yield b"\xff\xd8\xff\xe1\x01\x00"
        pytest.fail("oversized metadata should close the reader")

    with patch.object(video, "_MAX_MJPEG", 64):
        await video._read_frames(SimpleNamespace(iter_chunked=chunks), True, pytest.fail)


async def test_one_mjpeg_request_keeps_only_latest_frame(flow_hass):
    """A stalled receiver skips old images even across split markers and headers."""
    body = asyncio.Queue()
    written = asyncio.Event()
    requests = []

    async def camera(request):
        requests.append(request.headers.get("Authorization"))
        stream = web.StreamResponse(headers={"Content-Type": "multipart/x-mixed-replace; boundary=b"})
        await stream.prepare(request)
        while (chunk := await body.get()) is not None:
            await stream.write(chunk)
            written.set()
        return stream

    app = web.Application()
    app.router.add_get("/stream", camera)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        uri = server.make_url("/stream").with_user("k2").with_password("test")
        entity = SimpleNamespace(stream_source=AsyncMock(return_value=str(uri)))
        with patch(LOOKUP, return_value=entity), patch.object(video, "async_get_clientsession", return_value=session):
            async with aclosing(video.camera_frames(flow_hass, ENTITY, 15)) as feed:
                first = asyncio.create_task(anext(feed))
                jpeg = _frame("red", 1280, 720)
                for chunk in (b"--b\r\nContent-Type: image/jpeg\r\n\r\n" + jpeg[:1], jpeg[1:-1], jpeg[-1:]):
                    written.clear()
                    body.put_nowait(chunk)
                    await asyncio.wait_for(written.wait(), 2)
                    await asyncio.sleep(0)
                frame = await asyncio.wait_for(first, 3)
                assert _pixel(frame)[0] > 240
                with Image.open(BytesIO(frame)) as image:
                    assert image.size == (960, 540)
                body.put_nowait(b"".join(b"\r\n--b\r\n\r\n" + _frame(colour)
                                         for colour in ("red", "green", "yellow", "blue")))
                await asyncio.sleep(0.1)
                assert _pixel(await anext(feed))[2] > 240
                entity.stream_source.assert_awaited_once()
                assert requests == [aiohttp.encode_basic_auth("k2", "test")]
            body.put_nowait(None)


@pytest.mark.parametrize("source", [None, "file:///tmp/test", "data:image/png;base64,",
                                    "rtmp://example.com/", "http://", "rtsp://bad\nsecret"])
async def test_reject_unsupported_camera_sources(flow_hass, source):
    entity = SimpleNamespace(stream_source=AsyncMock(return_value=source))
    with patch(LOOKUP, return_value=entity), patch.object(video, "async_get_clientsession") as session:
        with pytest.raises(video.CameraStreamUnavailable):
            await anext(video.camera_frames(flow_hass, ENTITY, 10))
        session.assert_not_called()


@pytest.mark.parametrize(("entity_id", "fps"), [("image.printer", 15), (ENTITY, True), (ENTITY, 31)])
async def test_validate_before_opening_camera(flow_hass, entity_id, fps):
    with patch(LOOKUP) as lookup, pytest.raises(video.CameraStreamUnavailable):
        await anext(video.camera_frames(flow_hass, entity_id, fps))
    lookup.assert_not_called()


class Feed:
    status = 200
    content_type = "multipart/x-mixed-replace"
    headers = {}

    def __init__(self, chunk):
        self.chunk = chunk
        self.started = asyncio.Event()
        self.closed = False
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.closed = True

    async def iter_chunked(self, size):
        self.started.set()
        if self.chunk:
            for start in range(0, len(self.chunk), size):
                yield self.chunk[start:start+size]
        await asyncio.Event().wait()


@pytest.mark.parametrize("block", [1, 7, 113, 65536])
@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
async def test_multipart_recovers_at_boundary_after_bogus_segment(flow_hass, block, newline):
    # A damaged APP length claims to contain all subsequent images. A valid
    # MIME boundary starts a new image even if the previous part was truncated.
    header = newline.join([b"--camera.part+1", b"Content-Type: image/jpeg", b"", b""])
    broken = b"\xff\xd8\xff\xe1\xff\xff" + _frame("red")
    payload = header + broken + newline + header + _frame("blue")
    feed = Feed(None)
    feed.headers = {"Content-Type": 'multipart/x-mixed-replace; boundary="camera.part+1"'}

    async def chunks(_):
        for pos in range(0, len(payload), block):
            yield payload[pos:pos + block]

    feed.iter_chunked = chunks
    entity = SimpleNamespace(stream_source=AsyncMock(return_value="https://camera.test/video"))
    with patch(LOOKUP, return_value=entity), patch.object(video, "async_get_clientsession") as session:
        session.return_value.get.return_value = feed
        async with aclosing(video.camera_frames(flow_hass, ENTITY, 24)) as source:
            assert _pixel(await anext(source))[2] > 240
        session.return_value.get.assert_called_once()
        assert feed.closed


@pytest.mark.parametrize("problem", ["oversize", "stall", "cancel", "redirect", "invalid"])
async def test_stops_and_releases_bad_http_feeds(flow_hass, problem):
    chunk = {"oversize": b"\xff\xd8" + b"B" * video._MAX_MJPEG,
             "invalid": b"\xff\xd8invalid\xff\xd9"}.get(problem)
    feed = Feed(chunk)
    if problem == "redirect":
        feed.status = 302
    entity = SimpleNamespace(stream_source=AsyncMock(return_value="http://k2:private@example.org/stream"))
    with patch(LOOKUP, return_value=entity), patch.object(video, "async_get_clientsession") as session, \
            patch.object(video, "_FRAME_TIMEOUT", 0.2):
        session.return_value.get.return_value = feed
        task = asyncio.create_task(anext(video.camera_frames(flow_hass, ENTITY, 30)))
        if problem == "cancel":
            await asyncio.wait_for(feed.started.wait(), 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(video.CameraStreamUnavailable) as exc:
                await task
            assert "private" not in str(exc.value)
        assert feed.closed
        assert session.return_value.get.call_args.kwargs["allow_redirects"] is False


async def test_rtsp_busy_loop_keeps_newest_decoded_image():
    """Hold the loop callback across a burst, then drain it before the next packet."""
    stop = Event()
    callbacks = []
    delivered = []
    loop = SimpleNamespace(call_soon_threadsafe=lambda fn, *args: callbacks.append((fn, args)))

    def drain():
        assert len(callbacks) == 1
        callback, args = callbacks.pop()
        callback(*args)

    def packet(*numbers):
        return SimpleNamespace(decode=lambda: [
            SimpleNamespace(width=32, height=16, number=number) for number in numbers
        ])

    def demux(video):
        assert video == 0
        yield packet(1)
        yield packet(2, 3)
        assert not delivered
        drain()
        assert delivered == [3]
        yield packet(4)
        drain()
        assert delivered == [3, 4]
        yield packet(5, 6)

    av = SimpleNamespace(logging=SimpleNamespace(Capture=lambda: nullcontext([])),
                         open=Mock(return_value=nullcontext(SimpleNamespace(demux=demux))))
    with patch.dict(sys.modules, av=av):
        video._read_rtsp("rtsp://camera.test/video", stop, loop, lambda frame: delivered.append(frame.number), "tcp")
    stop.set()
    drain()
    assert delivered == [3, 4]


@pytest.mark.parametrize(("transport", "protocols"), [
    (None, "rtsp,tcp"), ("tcp", "rtsp,tcp"), ("udp", "rtsp,tcp,rtp,udp"),
    ("udp_multicast", "rtsp,tcp,rtp,udp"), ("http", "rtsp,tcp,http"),
])
async def test_rtsp_keeps_worker_open_until_consumer_closes(flow_hass, transport, protocols):
    """Use deterministic packets to cover both HA versions without an RTSP service."""
    started, closed, advanced = Event(), Event(), Event()
    delivered = []
    entity = SimpleNamespace(stream_source=AsyncMock(return_value="rtsp://127.0.0.1:18554/printer"))
    if transport:
        entity.stream_options = {"rtsp_transport": transport, "protocol_whitelist": "file", "threads": "12"}

    class DamagedPacket(ValueError):
        pass

    def broken():
        raise DamagedPacket

    class ImageFrame:
        width, height = 1920, 1080

        def reformat(self, width, height, format):
            delivered.append(True)
            assert (width, height, format) == (960, 540, "rgb24")
            return SimpleNamespace(to_image=lambda: Image.new("RGB", (width, height), "blue"))

    class Source:
        def __enter__(self):
            started.set()
            return self

        def __exit__(self, *args):
            closed.set()

        def demux(self, video):
            assert video == 0
            for i in range(1000):
                if i >= 8:
                    advanced.set()
                if i == 3:
                    yield SimpleNamespace(decode=broken)
                else:
                    yield SimpleNamespace(decode=lambda: [ImageFrame()])
                closed.wait(0.02)

    source = Mock(return_value=Source())
    av = SimpleNamespace(logging=SimpleNamespace(Capture=lambda: nullcontext([])), open=source,
                         error=SimpleNamespace(InvalidDataError=DamagedPacket))
    with patch(LOOKUP, return_value=entity), patch.dict(sys.modules, av=av):
        async with aclosing(video.camera_frames(flow_hass, ENTITY, 24)) as frames:
            assert _pixel(await asyncio.wait_for(anext(frames), 3))[2] > 240
            assert await asyncio.to_thread(advanced.wait, 2)
            assert len(delivered) == 1
            assert _pixel(await asyncio.wait_for(anext(frames), 3))[2] > 240
            assert started.is_set() and not closed.is_set()
        assert closed.is_set()
        assert source.call_count == 1
        options = source.call_args.kwargs["options"]
        assert options["rtsp_transport"] == (transport or "tcp")
        assert options["protocol_whitelist"] == protocols
        assert options["threads"] == "1"
        assert options["allowed_media_types"] == "video"
        assert source.call_args.kwargs["format"] == "rtsp"
        entity.stream_source.assert_awaited_once()


@pytest.mark.parametrize("transport", ["udp+tcp", "file", True])
async def test_unrecognized_rtsp_transport_does_not_launch_a_reader(flow_hass, transport):
    entity = SimpleNamespace(stream_source=AsyncMock(return_value="rtsp://127.0.0.1/test"),
                             stream_options={"rtsp_transport": transport})
    with patch(LOOKUP, return_value=entity), patch.object(video, "_read_rtsp") as worker:
        with pytest.raises(video.CameraStreamUnavailable):
            await anext(video.camera_frames(flow_hass, ENTITY, 24))
        worker.assert_not_called()


async def test_cancel_rtsp_during_startup_stops_worker(flow_hass):
    entity = SimpleNamespace(stream_source=AsyncMock(return_value="rtsp://127.0.0.1/test"))
    started, stopped = Event(), Event()

    def worker(source, stop, loop, offer, transport):
        assert transport == "tcp"
        started.set()
        if stop.wait(3):
            stopped.set()

    with patch(LOOKUP, return_value=entity), patch.object(video, "_read_rtsp", worker):
        task = asyncio.create_task(anext(video.camera_frames(flow_hass, ENTITY, 30)))
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert stopped.is_set()


async def test_cancel_during_rtsp_teardown_waits_for_worker(flow_hass):
    entity = SimpleNamespace(stream_source=AsyncMock(return_value="rtsp://127.0.0.1/test"))
    closing = asyncio.Event()
    release, closed = Event(), Event()

    def worker(source, stop, loop, offer, transport):
        loop.call_soon_threadsafe(offer, None)
        if stop.wait(3):
            loop.call_soon_threadsafe(closing.set)
            release.wait(3)
        closed.set()

    with patch(LOOKUP, return_value=entity), patch.object(video, "_read_rtsp", worker):
        task = asyncio.create_task(anext(video.camera_frames(flow_hass, ENTITY, 24)))
        try:
            await asyncio.wait_for(closing.wait(), 2)
            task.cancel()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed.is_set()


async def test_digest_mjpeg_uses_provider_settings_without_auth_in_url(flow_hass):
    entry = SimpleNamespace(domain="mjpeg", options={"authentication": "digest", "verify_ssl": False})
    entity = SimpleNamespace(stream_source=AsyncMock(return_value="https://k2:secret@camera.test/video"),
                             platform=SimpleNamespace(config_entry=entry))
    with patch(LOOKUP, return_value=entity), patch.object(video, "async_get_clientsession") as session:
        session.return_value.get.return_value = Feed(_frame("blue"))
        async with aclosing(video.camera_frames(flow_hass, ENTITY, 10)) as source:
            assert _pixel(await anext(source))[2] > 240
        args, kwargs = session.return_value.get.call_args
        assert str(args[0]) == "https://camera.test/video"
        assert isinstance(kwargs["middlewares"][0], aiohttp.DigestAuthMiddleware)
        assert "headers" not in kwargs
        session.assert_called_once_with(flow_hass, verify_ssl=False)


@pytest.mark.parametrize("auth,verify", [("digest", False), ("basic", True), ("unexpected", True)])
async def test_generic_camera_honours_advanced_authentication(flow_hass, auth, verify):
    from homeassistant.components.generic.camera import GenericCamera

    options = {"advanced": {"authentication": auth, "verify_ssl": verify, "framerate": 10},
               "stream_source": "https://camera.test/video", "content_type": "image/jpeg",
               "username": "k2", "password": "sample"}
    entity = GenericCamera(flow_hass, options, "test_id", "Printer")
    entity.platform = SimpleNamespace(config_entry=SimpleNamespace(domain="generic", options=options))
    with patch(LOOKUP, return_value=entity), patch.object(video, "async_get_clientsession") as session:
        session.return_value.get.return_value = Feed(_frame("blue"))
        async with aclosing(video.camera_frames(flow_hass, ENTITY, 10)) as source:
            if auth == "unexpected":
                with pytest.raises(video.CameraStreamUnavailable):
                    await anext(source)
                session.return_value.get.assert_not_called()
                return
            assert _pixel(await anext(source))[2] > 240
        session.assert_called_once_with(flow_hass, verify_ssl=verify)
        args, kwargs = session.return_value.get.call_args
        assert str(args[0]) == "https://camera.test/video"
        assert kwargs["allow_redirects"] is False
        if auth == "digest":
            assert isinstance(kwargs["middlewares"][0], aiohttp.DigestAuthMiddleware)
            assert "headers" not in kwargs
        else:
            assert kwargs["headers"]["Authorization"] == aiohttp.encode_basic_auth("k2", "sample")
            assert "middlewares" not in kwargs


@pytest.mark.parametrize("domain", ["generic", "mjpeg"])
async def test_unknown_authentication_never_sends_basic_credentials(flow_hass, domain):
    options = {"authentication": "unsupported"}
    entry = SimpleNamespace(domain=domain, options={"advanced": options} if domain == "generic" else options)
    entity = SimpleNamespace(stream_source=AsyncMock(return_value="https://k2:sample@camera.test/video"),
                             platform=SimpleNamespace(config_entry=entry))
    with patch(LOOKUP, return_value=entity), patch.object(video, "async_get_clientsession") as session:
        session.return_value.get.return_value = Feed(_frame("blue"))
        async with aclosing(video.camera_frames(flow_hass, ENTITY, 10)) as source:
            with pytest.raises(video.CameraStreamUnavailable):
                await anext(source)
        session.return_value.get.assert_not_called()


@pytest.mark.parametrize("damage", ["jpeg", "truncated", "segment", "continuous"])
async def test_mjpeg_recovery_requires_fresh_valid_frames(flow_hass, damage):
    feed = Feed(None)
    decoded = asyncio.Event()
    count = 0
    bad = {"truncated": _frame("red")[:35] + b"\xff\xd9",
           "segment": b"\xff\xd8\xff\xe1\x00\x01\xff\xd9"}.get(damage, b"\xff\xd8broken\xff\xd9")

    async def chunks(_):
        yield _frame("blue")
        await decoded.wait()
        while True:
            yield bad
            await asyncio.sleep(0.08)
            if damage != "continuous":
                yield _frame("red")
                await asyncio.Event().wait()

    def convert(raw):
        nonlocal count
        count += 1
        return original(raw)

    feed.iter_chunked = chunks
    original = video._scale_mjpeg
    entity = SimpleNamespace(stream_source=AsyncMock(return_value="https://camera.test/video"))
    with (patch(LOOKUP, return_value=entity), patch.object(video, "async_get_clientsession") as session,
          patch.object(video, "_FRAME_TIMEOUT", 0.45), patch.object(video, "_scale_mjpeg", convert)):
        session.return_value.get.return_value = feed
        async with aclosing(video.camera_frames(flow_hass, ENTITY, 30)) as source:
            assert _pixel(await anext(source))[2] > 240
            decoded.set()
            if damage == "continuous":
                with pytest.raises(video.CameraStreamUnavailable):
                    await asyncio.wait_for(anext(source), 1.5)
            else:
                assert _pixel(await asyncio.wait_for(anext(source), 1.5))[0] > 240
            if damage == "jpeg" or damage == "continuous":
                assert 3 <= count <= 16
        session.return_value.get.assert_called_once()
        assert feed.closed


@pytest.mark.parametrize("transport", ["rtsp", "mjpeg"])
async def test_noisy_frame_stays_within_limit_without_reconnect(flow_hass, transport):
    # Deterministic monochrome noise exceeds the wire limit at both normal
    # JPEG quality settings. The following clean frame should be full size.
    size = (960, 540)
    noisy = Image.frombytes("1", size, Random(21).randbytes(960 * 540 // 8)).convert("RGB")
    normal = Image.new("RGB", size, "blue")
    released = Event()
    advance = Event()

    def rtsp_reader(source, stop, loop, offer, transport):
        def frame(image):
            return SimpleNamespace(width=image.width, height=image.height, reformat=lambda **kw:
                                   SimpleNamespace(to_image=image.copy))

        try:
            loop.call_soon_threadsafe(offer, frame(noisy))
            while not advance.wait(0.01):
                if stop.is_set():
                    return
            loop.call_soon_threadsafe(offer, frame(normal))
            stop.wait(2)
        finally:
            released.set()

    async def mjpeg_reader(hass, url, options, offer):
        try:
            for image in (noisy, normal):
                raw = BytesIO()
                image.save(raw, "JPEG", quality=99, comment=b"private-recording-location")
                offer(raw.getvalue())
                while not advance.is_set():
                    await asyncio.sleep(0.01)
            await asyncio.Event().wait()
        finally:
            released.set()

    scheme = "rtsp" if transport == "rtsp" else "http"
    entity = SimpleNamespace(stream_source=AsyncMock(return_value=f"{scheme}://camera.test/stream"))
    with (patch(LOOKUP, return_value=entity), patch.object(video, "_read_rtsp", rtsp_reader),
          patch.object(video, "_read_mjpeg", mjpeg_reader)):
        async with aclosing(video.camera_frames(flow_hass, ENTITY, 24)) as frames:
            try:
                first = await asyncio.wait_for(anext(frames), 1)
                _pixel(first)
                with Image.open(BytesIO(first)) as image:
                    assert image.size == (720, 405)
            finally:
                advance.set()
            second = await asyncio.wait_for(anext(frames), 1)
            assert _pixel(second)[2] > 240
            with Image.open(BytesIO(second)) as image:
                assert image.size == size
        assert released.is_set()
        entity.stream_source.assert_awaited_once()


@pytest.mark.parametrize("recovers", [True, False])
async def test_unencodable_frames_keep_the_original_deadline(flow_hass, recovers):
    feed = Feed(None)
    clean = _frame("blue")
    noisy = Image.frombytes("1", (960, 540), Random(71).randbytes(960 * 540 // 8))
    raw = BytesIO()
    noisy.convert("RGB").save(raw, "JPEG", quality=99)
    attempts = 0
    original = video._scale_mjpeg

    async def chunks(_):
        while True:
            if attempts and recovers:
                yield clean
                await asyncio.Event().wait()
            yield raw.getvalue()
            await asyncio.sleep(0.04)

    def convert(frame):
        nonlocal attempts
        encoded = original(frame)
        if encoded is None:
            attempts += 1
        return encoded

    feed.iter_chunked = chunks
    entity = SimpleNamespace(stream_source=AsyncMock(return_value="https://camera.test/video"))
    with (patch(LOOKUP, return_value=entity), patch.object(video, "async_get_clientsession") as session,
          patch.object(video, "_FRAME_TIMEOUT", 0.6), patch.object(video, "_MAX_FRAME", 12_000),
          patch.object(video, "_scale_mjpeg", convert)):
        session.return_value.get.return_value = feed
        async with aclosing(video.camera_frames(flow_hass, ENTITY, 24)) as frames:
            if recovers:
                assert _pixel(await asyncio.wait_for(anext(frames), 1.5))[2] > 240
            else:
                with pytest.raises(video.CameraStreamUnavailable):
                    await asyncio.wait_for(anext(frames), 1.5)
        assert 1 <= attempts <= 17
        assert feed.closed
        session.return_value.get.assert_called_once()


async def test_final_mjpeg_frame_survives_reader_close(flow_hass):
    feed = Feed(None)
    last = asyncio.Event()
    drained = asyncio.Event()

    async def chunks(_):
        yield _frame("red")
        await last.wait()
        yield _frame("blue")
        drained.set()

    feed.iter_chunked = chunks
    entity = SimpleNamespace(stream_source=AsyncMock(return_value="https://camera.test/video"))
    with patch(LOOKUP, return_value=entity), patch.object(video, "async_get_clientsession") as session:
        session.return_value.get.return_value = feed
        async with aclosing(video.camera_frames(flow_hass, ENTITY, 24)) as source:
            assert _pixel(await anext(source))[0] > 240
            last.set()
            await asyncio.wait_for(drained.wait(), 1)
            await asyncio.sleep(0)
            assert feed.closed
            assert _pixel(await anext(source))[2] > 240
            with pytest.raises(video.CameraStreamUnavailable):
                await asyncio.wait_for(anext(source), 0.5)


async def test_oversized_decoded_picture_rejects_source_immediately(flow_hass):
    feed = Feed(_frame("blue", 64, 64))
    entity = SimpleNamespace(stream_source=AsyncMock(return_value="https://camera.test/video"))
    with (patch(LOOKUP, return_value=entity), patch.object(video, "async_get_clientsession") as session,
          patch.object(video, "_MAX_PIXELS", 2048)):
        session.return_value.get.return_value = feed
        with pytest.raises(video.CameraStreamUnavailable):
            await asyncio.wait_for(anext(video.camera_frames(flow_hass, ENTITY, 24)), 1)
        assert feed.closed


async def test_digest_challenge_and_frame_recovery_on_one_http_connection(flow_hass):
    """Exercise the real HA session and digest challenge against a local fixture."""
    from homeassistant.components import network
    from homeassistant.components.generic.camera import GenericCamera

    # The minimal flow fixture has no HTTP server or network startup.
    await network.async_get_adapters(flow_hass)
    requests = []
    release = asyncio.Event()
    finish = asyncio.Event()

    async def serve(request):
        method = request.headers.get("Authorization", "").split(" ", 1)[0]
        requests.append((method, request.transport))
        if not method:
            return web.Response(status=401, headers={
                "WWW-Authenticate": 'Digest realm="fixture", nonce="camera-nonce", algorithm=SHA-256, qop="auth"',
            })
        assert method == "Digest"
        assert "sample" not in request.headers["Authorization"]
        stream = web.StreamResponse(headers={"Content-Type": "multipart/x-mixed-replace; boundary=cam"})
        await stream.prepare(request)
        for picture in (_frame("blue"), b"\xff\xd8damaged\xff\xd9", _frame("red")):
            await stream.write(b"--cam\r\nContent-Type: image/jpeg\r\n\r\n" + picture + b"\r\n")
            if not release.is_set():
                await release.wait()
            else:
                await asyncio.sleep(0.1)
        await finish.wait()
        return stream

    app = web.Application()
    app.router.add_get("/live", serve)
    async with TestServer(app) as server:
        options = {"advanced": {"authentication": "digest", "verify_ssl": True, "framerate": 24},
                   "stream_source": str(server.make_url("/live")), "content_type": "image/jpeg",
                   "username": "printer", "password": "sample"}
        entity = GenericCamera(flow_hass, options, "test_id", "Printer")
        entity.platform = SimpleNamespace(config_entry=SimpleNamespace(domain="generic", options=options))
        try:
            with patch(LOOKUP, return_value=entity):
                async with aclosing(video.camera_frames(flow_hass, ENTITY, 24)) as source:
                    assert _pixel(await asyncio.wait_for(anext(source), 3))[2] > 240
                    release.set()
                    assert _pixel(await asyncio.wait_for(anext(source), 3))[0] > 240
                assert [method for method, _ in requests] == ["", "Digest"]
                assert requests[0][1] is requests[1][1]
        finally:
            release.set()
            finish.set()


async def test_provider_errors_are_sanitized(flow_hass):
    entity = SimpleNamespace(stream_source=AsyncMock(side_effect=ValueError("rtsp://user:secret@foo/")))
    with patch(LOOKUP, return_value=entity), pytest.raises(video.CameraStreamUnavailable) as exc:
        await anext(video.camera_frames(flow_hass, ENTITY, 15))
    assert "secret" not in repr(exc.value) and exc.value.__context__ is None
