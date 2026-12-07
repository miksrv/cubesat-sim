"""Live video: the camera in a browser, for as long as somebody is watching.

Added 2026-12-06 for the desk: the satellite in ``GROUND``, on mains, the
dashboard open, and a person who wants to see what the camera sees before a trip
rather than after it.

**PAYLOAD serves it, because PAYLOAD owns the camera.** The sensor is one
exclusive resource and a second process cannot open it, so the stream cannot
come from anywhere else. It is served on loopback only; DASHBOARD proxies it as
``/api/video``, so a browser meets one origin, and the camera is reachable only
where a profile runs the dashboard.

**It runs only while it is watched.** The first viewer starts the encoder, the
last one leaving stops it and arms the idle close exactly as a photograph does.
Every viewer is cut off after ``video.max_session_sec`` — a tab left open on a
laptop must not keep the camera and the SoC busy all evening — and at most
``video.max_viewers`` watch at once. Nothing is written to the card and nothing
goes over MQTT or the radio: a stream on the bus would crowd out the telemetry
the satellite exists to collect.

**The gate is PAYLOAD's, and it is asked twice.** On connect, and again whenever
``obc_status`` moves: a profile that does not say ``live_video: true``, a state
that refuses the camera, or a camera that stopped answering ends every stream
now rather than at the end of its session. ``revoke`` is that.

**It is MJPEG over HTTP** (``multipart/x-mixed-replace``) because a browser
renders it in a plain ``<img>`` — no player, no WebRTC, no codec negotiation —
and the Pi's hardware encoder produces the JPEGs, so the CPU does not pay.
"""

from __future__ import annotations

import functools
import json
import logging
import threading
import time
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from cubesat.common import config
from cubesat.payload.camera import CameraController

#: Bind address. Loopback only: DASHBOARD is the way in, and it runs only where
#: a profile asked for it.
HOST = "127.0.0.1"

#: The multipart boundary between frames.
BOUNDARY = "cubesat-frame"

#: No frame for this long means the encoder is not producing, and the viewer is
#: told so rather than left watching a still image that looks live.
FRAME_TIMEOUT_SEC = 5.0

#: Why a viewer was refused, one word each, for the page to branch on.
REFUSED_PROFILE = "profile"
REFUSED_STATE = "state"
REFUSED_CAMERA = "camera"
REFUSED_BUSY = "busy"

#: Why a stream ended, as logged.
ENDED_LEFT = "left"
ENDED_SESSION = "session_limit"
ENDED_REVOKED = "revoked"
ENDED_NO_FRAMES = "no_frames"

#: A gate: None to permit, or (sentence, code) to refuse.
Gate = Callable[[], "tuple[str, str] | None"]


class Refused(Exception):
    """A viewer that may not watch, with the reason in both spellings."""

    def __init__(self, reason: str, code: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.code = code


class LiveVideo:
    """The viewers, the latest frame, and the switch that runs the encoder."""

    def __init__(
        self,
        controller: CameraController,
        *,
        gate: Gate,
        on_change: Callable[[], None],
        log: logging.Logger | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._controller = controller
        self._gate = gate
        self._on_change = on_change
        self.log = log or logging.getLogger("payload.live")
        self._clock = clock
        #: Guards the frame and its sequence number; viewers wait on it.
        self._frames = threading.Condition()
        self._frame: bytes | None = None
        self._sequence = 0
        #: Bumped by ``revoke``: a viewer whose epoch is stale stops.
        self._epoch = 0
        #: Held across joining, leaving and the encoder switch, so a viewer
        #: arriving as the last one leaves cannot find the encoder being stopped
        #: under it.
        self._lifecycle = threading.Lock()
        self._viewers = 0
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # ── the server ──────────────────────────────────────────────────────────

    @property
    def port(self) -> int | None:
        """The bound port, or None when the server is not running."""
        return self._server.server_address[1] if self._server is not None else None

    def start(self) -> None:
        """Bind the loopback server. A failure costs live video, nothing else."""
        if self._server is not None:
            return
        try:
            server = _Server((HOST, config.VIDEO_PORT), self)
        except OSError as exc:
            self.log.error(
                "live video unavailable: cannot listen on %s:%s (%s)", HOST, config.VIDEO_PORT, exc
            )
            return
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever, name="live-video", daemon=True)
        self._thread.start()
        self.log.info("live video listening on %s:%d", HOST, self.port)

    def stop(self) -> None:
        """End every stream and close the server."""
        self.revoke("payload stopping")
        server, self._server = self._server, None
        if server is not None:
            server.shutdown()
            server.server_close()

    # ── state ───────────────────────────────────────────────────────────────

    @property
    def viewers(self) -> int:
        return self._viewers

    def as_dict(self) -> dict[str, Any]:
        return {
            "active": self._viewers > 0,
            "viewers": self._viewers,
            "max_session_sec": config.VIDEO_MAX_SESSION_SEC,
        }

    def revoke(self, why: str) -> None:
        """End every stream now. The last viewer out stops the encoder."""
        with self._frames:
            if self._viewers:
                self.log.info("live video revoked: %s", why)
            self._epoch += 1
            self._frames.notify_all()

    def _on_frame(self, frame: bytes) -> None:
        """The encoder's side: keep the newest frame and wake the viewers."""
        with self._frames:
            self._frame = frame
            self._sequence += 1
            self._frames.notify_all()

    # ── one viewer ──────────────────────────────────────────────────────────

    def serve(self, write: Callable[[bytes], None]) -> str:
        """Stream to one viewer until it leaves or is cut off; say why it ended.

        Raises ``Refused`` before anything is written, so the HTTP side can
        answer with a status instead of an empty stream.
        """
        epoch = self._join()
        ended = ENDED_LEFT
        try:
            deadline = self._clock() + config.VIDEO_MAX_SESSION_SEC
            with self._frames:
                seen = self._sequence
            while True:
                remaining = deadline - self._clock()
                if remaining <= 0:
                    ended = ENDED_SESSION
                    break
                with self._frames:
                    self._frames.wait_for(
                        functools.partial(self._moved, seen, epoch),
                        timeout=min(FRAME_TIMEOUT_SEC, remaining),
                    )
                    if self._epoch != epoch:
                        ended = ENDED_REVOKED
                        break
                    if self._sequence == seen:
                        # Woken by the timeout: either the session is over or
                        # the encoder has gone quiet.
                        ended = ENDED_SESSION if self._clock() >= deadline else ENDED_NO_FRAMES
                        break
                    seen, frame = self._sequence, self._frame
                if frame is not None:
                    write(_part(frame))
        except OSError:
            # The browser went away: a closed tab is the normal way to stop.
            ended = ENDED_LEFT
        finally:
            self._leave()
        self.log.info("live video viewer ended: %s", ended)
        return ended

    def _moved(self, seen: int, epoch: int) -> bool:
        """A new frame, or a revoke, since the viewer last looked."""
        return self._sequence != seen or self._epoch != epoch

    def _join(self) -> int:
        refused = self._gate()
        if refused is not None:
            raise Refused(*refused)
        with self._lifecycle:
            if self._viewers >= config.VIDEO_MAX_VIEWERS:
                raise Refused(
                    f"{self._viewers} already watching; the limit is {config.VIDEO_MAX_VIEWERS}",
                    REFUSED_BUSY,
                )
            if self._viewers == 0:
                try:
                    self._controller.start_stream(self._on_frame)
                except Exception as exc:
                    self.log.exception("live video could not start")
                    raise Refused(
                        f"The camera could not start video: {exc}", REFUSED_CAMERA
                    ) from exc
            self._viewers += 1
            with self._frames:
                epoch = self._epoch
        self._on_change()
        return epoch

    def _leave(self) -> None:
        with self._lifecycle:
            self._viewers -= 1
            if self._viewers == 0:
                self._controller.stop_stream()
                with self._frames:
                    self._frame = None
        self._on_change()


def _part(frame: bytes) -> bytes:
    head = (
        f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\nContent-Length: {len(frame)}\r\n\r\n"
    ).encode("ascii")
    return head + frame + b"\r\n"


#: How long a write to one viewer may block before that viewer counts as gone.
#: A phone that went to sleep with the tab open stops reading without closing,
#: and without this its stream would hold the camera until TCP gave up, which
#: is minutes, and the session limit would not fire because it is checked
#: between frames.
WRITE_TIMEOUT_SEC = 10.0


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "cubesat-payload"
    sys_version = ""
    #: StreamRequestHandler applies this to the socket. See WRITE_TIMEOUT_SEC.
    timeout = WRITE_TIMEOUT_SEC

    def do_GET(self) -> None:  # noqa: N802 — BaseHTTPRequestHandler's spelling
        live: LiveVideo = self.server.live  # type: ignore[attr-defined]
        if self.path.split("?")[0] != "/stream":
            self._refuse(HTTPStatus.NOT_FOUND, "no such endpoint", "not_found")
            return
        started = False

        def write(chunk: bytes) -> None:
            nonlocal started
            if not started:
                started = True
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={BOUNDARY}")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
            self.wfile.write(chunk)
            self.wfile.flush()

        self.close_connection = True
        try:
            live.serve(write)
        except Refused as exc:
            status = (
                HTTPStatus.SERVICE_UNAVAILABLE if exc.code == REFUSED_BUSY else HTTPStatus.FORBIDDEN
            )
            self._refuse(status, exc.reason, exc.code)
            return
        if not started:
            # Ended before a single frame: say why instead of an empty 200.
            self._refuse(HTTPStatus.SERVICE_UNAVAILABLE, "no video frames arrived", "no_frames")

    def _refuse(self, status: HTTPStatus, reason: str, code: str) -> None:
        body = json.dumps({"error": reason, "reason_code": code}).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:
        logging.getLogger("payload.live").debug("%s - %s", self.address_string(), fmt % args)


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], live: LiveVideo) -> None:
        super().__init__(address, _Handler)
        self.live = live
