"""Continuous video from a camera selected and authorised by the Desktop bridge."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from io import BytesIO
import re
import threading
import time

import aiohttp
from PIL import Image
from yarl import URL

from homeassistant.const import (
    CONF_AUTHENTICATION, CONF_VERIFY_SSL, HTTP_BASIC_AUTHENTICATION, HTTP_DIGEST_AUTHENTICATION,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .desktop_controls import DesktopError


_MAX_FRAME = 220_000
_MAX_MJPEG = 4 * 1024 * 1024
_HEADER_LIMIT = 8192
_PART_SIZE = re.compile(rb"^content-length:[ \t]*([0-9]{1,10})[ \t]*\r?$", re.I | re.M)
# Skip stuffed bytes, fill bytes, standalone TEM and restart markers in scan data.
_JPEG_MARKER = re.compile(rb"\xff([^\x00\x01\xd0-\xd7\xff])")
# RTSP still uses a TCP control channel for UDP media. Only enable the protocols
# required by the transport selected on the Home Assistant camera.
_RTSP_PROTOCOLS = {
    "tcp": "rtsp,tcp",
    "udp": "rtsp,tcp,rtp,udp",
    "udp_multicast": "rtsp,tcp,rtp,udp",
    "http": "rtsp,tcp,http",
}
_MAX_PIXELS = 3840 * 2160
_FRAME_TIMEOUT = 8
_WIDTH, _HEIGHT = 960, 540


class CameraStreamUnavailable(DesktopError):
    """The selected entity has no usable video feed. Still images can be tried."""


def _jpeg(image: Image.Image) -> bytes | None:
    """Strip metadata and skip the frame if even the reduced JPEG is too large."""
    image.info.clear()
    # High-contrast noise can exceed the wire budget at both normal
    # qualities. Reduce only that frame and keep the source connected.
    for quality, reduce_size in ((74, False), (48, False), (65, True)):
        if reduce_size:
            image.thumbnail((_WIDTH * 3 // 4, _HEIGHT * 3 // 4), Image.Resampling.BILINEAR)
        output = BytesIO()
        image.save(output, format="JPEG", quality=quality)
        if output.tell() <= _MAX_FRAME:
            return output.getvalue()
    return None


def _scale_mjpeg(raw):
    with Image.open(BytesIO(raw), formats=["JPEG"]) as image:
        if image.width * image.height > _MAX_PIXELS or min(image.size) < 2:
            raise CameraStreamUnavailable("Invalid camera dimensions")
        image.thumbnail((_WIDTH, _HEIGHT), Image.Resampling.BILINEAR, reducing_gap=1.0)
        return _jpeg(image.convert("RGB"))


def _scale_rtsp(image):
    scale = min(_WIDTH / image.width, _HEIGHT / image.height, 1.0)
    resized = image.reformat(width=max(1, round(image.width * scale)),
                             height=max(1, round(image.height * scale)), format="rgb24")
    return _jpeg(resized.to_image())


async def _read_mjpeg(hass, url, options, offer):
    """Keep one HTTP connection open, including for authenticated HA MJPEG cameras."""
    verify = options.get(CONF_VERIFY_SSL, True)
    if type(verify) is not bool:
        raise ValueError
    kwargs = {}
    if url.user is not None:
        auth = options.get(CONF_AUTHENTICATION, HTTP_BASIC_AUTHENTICATION)
        if auth == HTTP_DIGEST_AUTHENTICATION:
            kwargs["middlewares"] = (aiohttp.DigestAuthMiddleware(url.user, url.password or ""),)
        elif auth == HTTP_BASIC_AUTHENTICATION:
            kwargs["headers"] = {"Authorization": aiohttp.encode_basic_auth(url.user, url.password or "")}
        else:
            raise ValueError("Unsupported camera authentication")
        url = url.with_user(None)
    session = async_get_clientsession(hass, verify_ssl=verify)
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=5, sock_read=_FRAME_TIMEOUT)
    async with session.get(url, timeout=timeout, allow_redirects=False, auto_decompress=False, **kwargs) as response:
        if response.status != 200 or response.content_type not in (
            "multipart/x-mixed-replace", "multipart/mixed", "video/x-motion-jpeg",
            "video/mjpeg", "video/x-mjpeg", "application/octet-stream",
        ):
            return

        multipart = response.content_type.startswith("multipart/")
        boundary = ""
        if multipart:
            mime = aiohttp.helpers.parse_mimetype(response.headers.get("Content-Type", ""))
            boundary = mime.parameters.get("boundary", "")
        await _read_frames(response.content, multipart, offer, boundary)


async def _frame_chunks(content, boundary):
    """Mark MIME part breaks, retaining only a split delimiter across reads."""
    marker = None
    if 0 < len(boundary) <= 70 and boundary.isascii() and boundary.isprintable():
        marker = re.compile(rb"\n--" + re.escape(boundary.encode("ascii")) + rb"\r?\n")
    tail = b""
    async for chunk in content.iter_chunked(65536):
        if not marker:
            yield chunk
            continue
        block = tail + chunk
        start = len(tail)
        consumed = 0
        for part in marker.finditer(block):
            if part.start() > start:
                yield block[start:part.start()]
            yield None
            start = consumed = part.end()
        if start < len(block):
            yield block[start:]
        tail = block[max(consumed, len(block) - len(boundary) - 4):]


async def _read_frames(content, multipart, offer, boundary=""):
    """Parse bounded JPEGs, including raw streams and split multipart headers."""
    data = bytearray()
    offset = 0
    async for chunk in _frame_chunks(content, boundary):
        if chunk is None:
            # A corrupt length in a JPEG segment cannot consume the next part.
            data.clear()
            offset = 0
            continue
        data.extend(chunk)
        while True:
            if not offset:
                start = data.find(b"\xff\xd8")
                if start < 0:
                    del data[:-(_HEADER_LIMIT if multipart else 1)]
                    break
                limit = _MAX_MJPEG
                if multipart and data.endswith((b"\r\n\r\n", b"\n\n"), 0, start):
                    header = _PART_SIZE.search(data, max(0, start - _HEADER_LIMIT), start)
                    if header and 4 <= (size := int(header[1])) <= _MAX_MJPEG:
                        limit = size
                del data[:start]
                offset = 2
                damaged = False

            # Validate the outer end marker even on length-delimited parts.
            # A short length can land on an EXIF thumbnail's own end marker.
            marker = _JPEG_MARKER.search(data, offset, limit)
            if marker is None:
                if len(data) >= limit:
                    if limit == _MAX_MJPEG:
                        return
                    limit = _MAX_MJPEG  # Incorrect part size. Resume at the same marker.
                    continue
                offset = max(offset, len(data) - 1)  # A marker may span chunks.
                break
            end = marker.end()
            if marker[1] == b"\xd9":
                if not damaged:
                    offer(bytes(data[:end]))
                del data[:end]
                offset = 0
            elif marker[1] == b"\xd8":
                # Recover at the next image if a camera dropped a partial frame.
                if damaged:
                    # An untrusted segment can contain a complete thumbnail.
                    # Do not treat that as a new top-level picture.
                    offset = end
                else:
                    del data[:marker.start()]
                    offset, limit = 2, _MAX_MJPEG
            elif marker[1][0] < 0xc0:
                damaged = True
                offset = end
            elif len(data) < end + 2:
                offset = marker.start()
                break
            else:
                # APP, COM, scan headers and other segments have a big-endian
                # length that includes the two length bytes. Skip their payload.
                size = int.from_bytes(data[end:end + 2], "big")
                if end + size > _MAX_MJPEG:
                    return
                if size < 2:
                    damaged = True
                offset = end + max(2, size)


def _read_rtsp(source, stop, loop, offer, transport):
    """Decode off the event loop. The HA Stream dependency keeps RTSP secrets out of argv."""
    import av  # Installed by Home Assistant's stream component.

    # Keep draining the decoder while HA is busy. One queued callback takes
    # the newest picture, even if a single packet yielded several pictures.
    handoff = threading.Lock()
    pending = None

    def deliver():
        nonlocal pending
        with handoff:
            frame, pending = pending, None
        if not stop.is_set():
            offer(frame)

    options = {
        "rtsp_transport": transport, "allowed_media_types": "video",
        "protocol_whitelist": _RTSP_PROTOCOLS[transport], "max_pixels": str(_MAX_PIXELS),
        "threads": "1", "probesize": "65536", "analyzeduration": "100000",
    }
    # Only the worker touches the container, even during cancellation. Do not
    # modify the host's global FFmpeg log level or expose per-source diagnostics.
    if stop.is_set():
        return
    with av.logging.Capture() as logs, av.open(
        source, format="rtsp", options=options, timeout=(5, 3)
    ) as container:
        for packet in container.demux(video=0):
            logs.clear()
            if stop.is_set():
                return
            try:
                images = packet.decode()
            except av.error.InvalidDataError:
                # A single truncated RTP packet need not close a healthy source.
                # If no valid picture follows, the consumer's deadline stops us.
                continue
            for image in images:
                if stop.is_set() or image.width * image.height > _MAX_PIXELS or min(image.width, image.height) < 2:
                    return
                with handoff:
                    schedule = pending is None
                    pending = image
                if schedule:
                    loop.call_soon_threadsafe(deliver)


async def camera_frames(hass, entity_id: str, fps: int) -> AsyncIterator[bytes]:
    """Yield fresh JPEGs from one stream. Close the generator when the tile leaves."""
    from homeassistant.components.camera import get_camera_from_entity_id

    if (type(fps) is not int or fps not in (5, 10, 15, 24, 30)
            or not isinstance(entity_id, str) or not entity_id.startswith("camera.")):
        raise CameraStreamUnavailable("Invalid camera request.")

    # A provider supplies the URL. It never comes from layout YAML or a PC.
    # Keep exactly one pending frame even if the socket stops accepting writes.
    latest = asyncio.Queue(maxsize=1)
    stop = threading.Event()

    def offer(frame):
        if latest.full():
            latest.get_nowait()
        latest.put_nowait(frame)

    try:
        async with asyncio.timeout(_FRAME_TIMEOUT):
            camera = get_camera_from_entity_id(hass, entity_id)
            source = await camera.stream_source()
        if not isinstance(source, str) or not source or len(source) > 4096 or any(ord(c) < 32 for c in source):
            raise ValueError
        url = URL(source)
        if not url.host or url.scheme not in ("http", "https", "rtsp"):
            raise ValueError
        mjpeg = url.scheme != "rtsp"
        if mjpeg:
            entry = getattr(getattr(camera, "platform", None), "config_entry", None)
            if entry and entry.domain == "generic":
                # GenericCamera embeds credentials in stream_source(), but
                # keeps HTTP authentication and TLS policy in its advanced section.
                options = entry.options.get("advanced", entry.options)
            else:
                options = entry.options if entry and entry.domain == "mjpeg" else {}
            reader = hass.async_create_background_task(
                _read_mjpeg(hass, url, options, offer), "WHAT MJPEG reader"
            )
        else:
            options = getattr(camera, "stream_options", None) or {}
            transport = options.get("rtsp_transport") or "tcp"
            if not isinstance(transport, str) or transport not in _RTSP_PROTOCOLS:
                raise ValueError
            reader = hass.async_add_executor_job(
                _read_rtsp, source, stop, asyncio.get_running_loop(), offer, transport
            )
        def finished(_):
            # A provider may close just after the last frame. Do not overwrite
            # that picture with the end marker while the receiver is busy.
            if latest.empty():
                latest.put_nowait(None)

        reader.add_done_callback(finished)
        encode = _scale_mjpeg if mjpeg else _scale_rtsp
        period = 1 / fps
        due = 0
        try:
            while True:
                # One deadline per valid picture. A busy feed of damaged images
                # cannot reset it or exceed the requested decode rate.
                async with asyncio.timeout(_FRAME_TIMEOUT):
                    while True:
                        if (delay := due - time.monotonic()) > 0:
                            await asyncio.sleep(delay)
                        frame = None if reader.done() and latest.empty() else await latest.get()
                        if frame is None:
                            raise CameraStreamUnavailable("Camera stopped.")
                        # Count encoding time without bursting after backpressure.
                        due = max(time.monotonic() + period * 0.9, due + period)
                        try:
                            jpeg = await hass.async_add_executor_job(encode, frame)
                        except CameraStreamUnavailable:
                            raise
                        except (OSError, SyntaxError, ValueError):
                            if not mjpeg:
                                raise
                            continue
                        # Keep the original deadline when no encoding fits.
                        if jpeg is not None:
                            break
                yield jpeg
        finally:
            stop.set()
            if mjpeg:
                reader.cancel()
            # A tile can close during provider teardown. Cancelling the executor
            # future would release the bridge slot while PyAV is still reading.
            closed = asyncio.gather(reader, return_exceptions=True)
            try:
                await asyncio.shield(closed)
            except asyncio.CancelledError:
                await closed
                raise
    except Exception:
        # Source errors may include camera URLs, credentials and provider tokens.
        # Keep them out of the bridge, its replies and log records.
        pass
    raise CameraStreamUnavailable("Live camera video unavailable.")
