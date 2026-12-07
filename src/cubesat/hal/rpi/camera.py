"""Raspberry Pi Camera Module V2 (Sony IMX219) over Picamera2.

The camera is the one piece of hardware in this project with a *lifetime*: the
sensor is a single exclusive resource, opening it takes the better part of a
second, and a second ``Picamera2()`` in the same process is an error rather than
a second camera. So this driver opens once, on the first use, keeps the handle,
and gives it back in ``close()``. PAYLOAD is its only owner, and PAYLOAD is the
only service that may hold it — the ``video`` group membership in the unit file
is what that ownership looks like from outside.

``picamera2`` and ``libcamera`` are imported lazily, exactly as ``hal/i2c.py``
imports ``smbus2``: they install on a Raspberry Pi and nowhere else, and merely
importing this module — which the registry does on any machine — must not need
them.

**Nothing is drawn onto the pixels.** ``overlay`` is part of the ``Camera``
protocol and is accepted here, but this driver deliberately does not burn text
into the image. There is no imaging library in this project and adding one for
captioning would be a dependency bought for decoration; more to the point, a
science image with text stamped across it has been defaced — the caption cannot
be removed, and the pixels it covers are gone. PAYLOAD writes the same
information to a sidecar JSON file beside the photo instead, where it can be
read by a dashboard, indexed by a database and ignored by an image processor.
The text is still passed down here so that a driver which *does* draw — a future
model with a hardware overlay, say — needs no new plumbing.

Verified versus inferred
------------------------

The sensor's 3280 × 2464 maximum, the low-resolution preview stream, its YUV420
format and the 180° flip are all from ``docs/hardware-camera-module-v2.md``: the
flip is not a preference but a correction for how the module sits in the printed
frame (``hardware/models/frame/Cubesat_RaspbiCam_Frame.stl``), so an un-flipped
image is upside down.

The still size itself is a **setting** (``camera.resolution``), not a constant,
and it defaults well below the sensor maximum. A long mission is the case that
decides it — full resolution is 24 MB a frame off a bus and onto an SD card —
and that is a number somebody should be able to lower without a deploy.

Not in those notes: that the *achieved* still size equals the requested one.
Picamera2 may adjust a request to something the sensor supports, and the
``Photo`` dimensions below are the size that was asked for. Reading the size
back out of the live configuration would be more truthful, but the attribute
that holds it is not in our documentation, and guessing at a library API in
order to look precise is how a plausible wrong number gets published.

Live video (2026-12-06)
-----------------------

``start_stream`` reconfigures the same handle for video and runs Picamera2's
``MJPEGEncoder`` — the Pi's hardware JPEG encoder, so the CPU does not pay for
it — into a sink that hands each frame to PAYLOAD. A still taken while
streaming stops the encoder, switches to the still configuration, captures,
and switches back. All of that was tried on the satellite before it was written
down here (2026-12-06): 640 × 480 at 15 fps came out at 15.1 fps and about
11 kB a frame, the mid-stream still took 0.68 s and the stream resumed. That
``FileOutput`` receives exactly one JPEG per ``write`` was observed there too,
not read in the library's documentation.
"""

from __future__ import annotations

import io
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from cubesat.common import config
from cubesat.hal.interfaces import Photo

logger = logging.getLogger(__name__)

#: The sensor's maximum, for reference: 8 MP, 3280 × 2464. What is actually
#: captured comes from ``config.PHOTO_RESOLUTION``.
SENSOR_MAX_SIZE = (3280, 2464)
#: A low-resolution stream alongside the still. Picamera2 wants somewhere to run
#: the auto-exposure and auto-white-balance loops; without it the first frame
#: after a start is metered from nothing.
PREVIEW_SIZE = (640, 480)
PREVIEW_FORMAT = "YUV420"

#: 180°, because of how the module is mounted in the frame — see above.
FLIP_HORIZONTAL = 1
FLIP_VERTICAL = 1


#: The video stream's bitrate ceiling for the MJPEG encoder. 15 fps at the
#: measured ~11 kB a frame is ~1.4 Mbit/s, so this is headroom, not a squeeze.
VIDEO_BITRATE = 3_000_000


class CameraError(OSError):
    """The camera could not be opened or a capture failed."""


class _FrameSink(io.BufferedIOBase):
    """What the encoder writes into: one JPEG per ``write``, passed straight on."""

    def __init__(self, on_frame: Callable[[bytes], None]) -> None:
        super().__init__()
        self._on_frame = on_frame

    def writable(self) -> bool:
        return True

    def write(self, data: Any) -> int:
        frame = bytes(data)
        self._on_frame(frame)
        return len(frame)


class PiCamera:
    """One camera, opened once and closed once."""

    def __init__(
        self,
        still_size: tuple[int, int] | None = None,
        preview_size: tuple[int, int] = PREVIEW_SIZE,
    ) -> None:
        # Resolved here rather than in the signature so the configured value is
        # read when the driver is built, not when this module is imported.
        self._still_size = still_size if still_size is not None else config.PHOTO_RESOLUTION
        self._preview_size = preview_size
        #: The Picamera2 handle. Untyped because picamera2 ships no stubs and
        #: only installs on a Pi; the protocol this driver satisfies is what is
        #: actually checked.
        self._camera: Any = None
        #: Which configuration the handle is running: "still", "video" or None
        #: (open but stopped, or not open at all).
        self._mode: str | None = None
        #: The stream's sink while one is wanted, kept so a still can pause the
        #: stream and resume it into the same consumer.
        self._sink: _FrameSink | None = None

    # ── lifetime ────────────────────────────────────────────────────────────

    def _handle(self) -> Any:
        """The Picamera2 handle, created on first use and not yet configured.

        Deferred rather than done in ``__init__`` so that constructing the
        driver — which the registry does before anything has decided to take a
        photo — costs nothing and cannot fail. A profile that starts PAYLOAD for
        its environmental sensor alone never touches the camera at all.
        """
        if self._camera is not None:
            return self._camera
        try:
            from picamera2 import Picamera2
        except ImportError as exc:
            raise CameraError(
                "picamera2 is not installed, so there is no camera here. "
                "Set CUBESAT_MOCK_HARDWARE=1 to run without hardware."
            ) from exc
        self._camera = Picamera2()
        return self._camera

    def _transform(self) -> Any:
        from libcamera import Transform

        return Transform(hflip=FLIP_HORIZONTAL, vflip=FLIP_VERTICAL)

    def _halt(self) -> None:
        """Stop whatever the handle is running, leaving it open."""
        if self._mode == "video":
            self._camera.stop_recording()
        elif self._mode == "still":
            self._camera.stop()
        self._mode = None

    def _open(self) -> Any:
        """The live handle in the still configuration, switching to it if needed."""
        camera = self._handle()
        if self._mode == "still":
            return camera
        self._halt()
        camera.configure(
            camera.create_still_configuration(
                main={"size": self._still_size},
                lores={"size": self._preview_size, "format": PREVIEW_FORMAT},
                transform=self._transform(),
            )
        )
        camera.start()
        self._mode = "still"
        logger.info("camera opened at %dx%d", *self._still_size)
        return camera

    def _record(self) -> None:
        """Switch the handle to video and run the encoder into the sink."""
        from picamera2.encoders import MJPEGEncoder
        from picamera2.outputs import FileOutput

        camera = self._handle()
        self._halt()
        camera.configure(
            camera.create_video_configuration(
                main={"size": config.VIDEO_SIZE},
                transform=self._transform(),
                controls={"FrameRate": config.VIDEO_FPS},
            )
        )
        camera.start_recording(MJPEGEncoder(bitrate=VIDEO_BITRATE), FileOutput(self._sink))
        self._mode = "video"
        logger.info("video started at %dx%d, %d fps", *config.VIDEO_SIZE, config.VIDEO_FPS)

    def start_stream(self, on_frame: Callable[[bytes], None]) -> None:
        self._sink = _FrameSink(on_frame)
        self._record()

    def stop_stream(self) -> None:
        if self._sink is None:
            return
        self._sink = None
        if self._mode == "video":
            self._halt()
            logger.info("video stopped")

    def close(self) -> None:
        """Give the sensor back. Idempotent, because shutdown paths overlap."""
        if self._camera is None:
            return
        self._sink = None
        self._halt()
        camera, self._camera = self._camera, None
        camera.close()
        logger.info("camera closed")

    # ── the Camera protocol ─────────────────────────────────────────────────

    def probe(self) -> bool:
        """Whether the camera opens at all. The DEPLOY self-test asks this.

        Broad by intent: Picamera2 raises its own exception types for a missing
        ribbon cable, a camera already claimed by another process and a
        misconfigured stream, and none of them is in our documentation. What
        DEPLOY needs to know is "yes" or "no", and every one of those is a no.
        """
        try:
            self._open()
        except Exception as exc:
            logger.error("camera did not open: %s", exc)
            return False
        return True

    def capture(self, path: Path, *, overlay: str | None = None) -> Photo:
        """Save one JPEG to ``path``.

        A request object rather than ``capture_file`` so the buffer is released
        explicitly: the still stream at full resolution is 24 MB per frame, and
        a mission that leaks one of those per capture exhausts CMA memory long
        before it exhausts the SD card.
        """
        if overlay is not None:
            # Said at debug because it is the answer to "why is there no text on
            # my photo?", and that question is asked at a bench, not in flight.
            logger.debug("overlay text is filed beside the photo, not drawn on it: %s", overlay)
        camera = self._open()
        path.parent.mkdir(parents=True, exist_ok=True)
        # Stamped before the shutter rather than after: the capture itself takes
        # a moment, and the time the photo is *of* is the time it started.
        taken_at = time.time()
        request = camera.capture_request()
        try:
            request.save("main", str(path))
        finally:
            request.release()
            if self._sink is not None:
                # A still taken mid-stream: the viewer gets their video back.
                self._record()
        width, height = self._still_size
        return Photo(path=path, width=width, height=height, taken_at=taken_at)
