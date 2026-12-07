"""Live video: who may watch, for how long, and that the camera follows the viewers."""

from __future__ import annotations

import http.client
import json
import threading
import time

import pytest

from cubesat.common import config
from cubesat.payload import live as live_module
from cubesat.payload.camera import CameraController
from cubesat.payload.live import (
    BOUNDARY,
    ENDED_LEFT,
    ENDED_NO_FRAMES,
    ENDED_REVOKED,
    ENDED_SESSION,
    REFUSED_BUSY,
    REFUSED_CAMERA,
    REFUSED_PROFILE,
    LiveVideo,
    Refused,
)
from tests.unit.payload.test_camera import JPEG_BYTES, FakeCamera


def wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return False


class Harness:
    """A LiveVideo over a real controller and a fake camera, gate in the test's hands."""

    def __init__(self, tmp_path) -> None:
        self.camera = FakeCamera()
        self.controller = CameraController(
            self.camera, photos_dir=tmp_path / "photos", scratch_dir=tmp_path / "scratch"
        )
        self.refusal: tuple[str, str] | None = None
        self.changes = 0
        self.live = LiveVideo(self.controller, gate=lambda: self.refusal, on_change=self._changed)

    def _changed(self) -> None:
        self.changes += 1

    def watch(self, fail_after: int | None = None):
        """Start one viewer on a thread; returns (frames, result, thread)."""
        frames: list[bytes] = []
        result: dict[str, object] = {}

        def write(chunk: bytes) -> None:
            if fail_after is not None and len(frames) >= fail_after:
                raise BrokenPipeError("tab closed")
            frames.append(chunk)

        def run() -> None:
            try:
                result["ended"] = self.live.serve(write)
            except Refused as exc:
                result["refused"] = exc.code

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return frames, result, thread

    def feed_until(self, predicate, timeout=3.0) -> bool:
        """Emit frames until ``predicate`` holds, as an encoder would."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.camera.emit()
            if predicate():
                return True
            time.sleep(0.005)
        return False


@pytest.fixture
def harness(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "VIDEO_MAX_SESSION_SEC", 30.0)
    monkeypatch.setattr(config, "VIDEO_MAX_VIEWERS", 2)
    # Not under test here; a real window would leave a timer running.
    monkeypatch.setattr(config, "CAMERA_IDLE_CLOSE_SEC", 0.0)
    h = Harness(tmp_path)
    yield h
    h.live.stop()
    h.controller.close()


def test_the_first_viewer_starts_the_encoder_and_gets_frames(harness):
    frames, result, thread = harness.watch()
    assert wait_until(lambda: harness.controller.streaming)
    assert harness.feed_until(lambda: len(frames) >= 2)
    assert frames[0].startswith(f"--{BOUNDARY}\r\nContent-Type: image/jpeg".encode())
    assert frames[0].endswith(JPEG_BYTES + b"\r\n")
    assert harness.live.as_dict()["active"] is True
    harness.live.revoke("test over")
    thread.join(2)
    assert result["ended"] == ENDED_REVOKED


def test_the_last_viewer_leaving_stops_the_encoder(harness):
    frames, result, thread = harness.watch(fail_after=1)
    assert wait_until(lambda: harness.controller.streaming)
    harness.feed_until(lambda: not thread.is_alive())
    thread.join(2)
    # A closed tab is the ordinary way to stop watching, not an error.
    assert result["ended"] == ENDED_LEFT
    assert harness.controller.streaming is False
    assert harness.camera.on_frame is None
    assert harness.live.viewers == 0


def test_a_second_viewer_shares_the_running_encoder(harness):
    _, _, first = harness.watch()
    assert wait_until(lambda: harness.live.viewers == 1)
    _, _, second = harness.watch()
    assert wait_until(lambda: harness.live.viewers == 2)
    assert harness.camera.streams == 1
    harness.live.revoke("test over")
    first.join(2)
    second.join(2)
    assert harness.controller.streaming is False


def test_viewers_beyond_the_limit_are_refused(harness):
    harness.watch()
    harness.watch()
    assert wait_until(lambda: harness.live.viewers == 2)
    with pytest.raises(Refused) as refused:
        harness.live.serve(lambda _chunk: None)
    assert refused.value.code == REFUSED_BUSY
    harness.live.revoke("test over")


def test_a_closed_gate_refuses_before_the_camera_is_touched(harness):
    harness.refusal = ("Live video is not permitted in profile FLIGHT", REFUSED_PROFILE)
    with pytest.raises(Refused) as refused:
        harness.live.serve(lambda _chunk: None)
    assert refused.value.code == REFUSED_PROFILE
    assert harness.camera.streams == 0


def test_a_camera_that_cannot_start_video_is_a_refusal(harness):
    harness.camera.fail = True
    with pytest.raises(Refused) as refused:
        harness.live.serve(lambda _chunk: None)
    assert refused.value.code == REFUSED_CAMERA
    assert harness.live.viewers == 0


def test_a_session_ends_at_its_limit(harness, monkeypatch):
    # A tab forgotten on a laptop must not run the camera all evening.
    monkeypatch.setattr(config, "VIDEO_MAX_SESSION_SEC", 0.2)
    frames, result, thread = harness.watch()
    harness.feed_until(lambda: not thread.is_alive())
    thread.join(2)
    assert result["ended"] == ENDED_SESSION
    assert frames


def test_a_session_ending_while_waiting_for_a_frame_says_so(harness, monkeypatch):
    monkeypatch.setattr(config, "VIDEO_MAX_SESSION_SEC", 0.1)
    _, result, thread = harness.watch()
    thread.join(2)
    assert result["ended"] == ENDED_SESSION


def test_an_encoder_that_goes_quiet_ends_the_stream(harness, monkeypatch):
    # A still image that looks live is a plausible wrong picture.
    monkeypatch.setattr(live_module, "FRAME_TIMEOUT_SEC", 0.05)
    frames, result, thread = harness.watch()
    thread.join(2)
    assert result["ended"] == ENDED_NO_FRAMES
    assert frames == []


def test_every_join_and_leave_is_announced(harness):
    _, _, thread = harness.watch()
    assert wait_until(lambda: harness.changes == 1)
    harness.live.revoke("test over")
    thread.join(2)
    assert harness.changes == 2


def test_the_status_reports_the_session_limit(harness):
    assert harness.live.as_dict() == {"active": False, "viewers": 0, "max_session_sec": 30.0}


# ── over HTTP ───────────────────────────────────────────────────────────────


@pytest.fixture
def served(harness):
    harness.live.start()
    assert harness.live.port
    return harness


def get(port: int, path: str = "/stream") -> http.client.HTTPResponse:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    connection.request("GET", path)
    return connection.getresponse()


def test_the_stream_is_multipart_jpeg_over_loopback(served):
    def feed():
        served.feed_until(lambda: False, timeout=1.0)

    threading.Thread(target=feed, daemon=True).start()
    response = get(served.live.port)
    assert response.status == 200
    assert response.getheader("Content-Type") == f"multipart/x-mixed-replace; boundary={BOUNDARY}"
    assert response.getheader("Cache-Control") == "no-store"
    chunk = response.read1(4096)
    assert chunk.startswith(f"--{BOUNDARY}".encode())
    response.close()
    assert wait_until(lambda: served.live.viewers == 0, timeout=3.0)


def test_a_refusal_is_a_status_with_the_reason(served):
    served.refusal = ("Live video is not permitted in profile FLIGHT", REFUSED_PROFILE)
    response = get(served.live.port)
    assert response.status == 403
    assert json.loads(response.read()) == {
        "error": "Live video is not permitted in profile FLIGHT",
        "reason_code": REFUSED_PROFILE,
    }


def test_too_many_viewers_is_unavailable_rather_than_forbidden(served, monkeypatch):
    monkeypatch.setattr(config, "VIDEO_MAX_VIEWERS", 0)
    response = get(served.live.port)
    assert response.status == 503
    assert json.loads(response.read())["reason_code"] == REFUSED_BUSY


def test_a_stream_with_no_frames_is_unavailable_rather_than_empty(served, monkeypatch):
    monkeypatch.setattr(live_module, "FRAME_TIMEOUT_SEC", 0.05)
    response = get(served.live.port)
    assert response.status == 503
    assert json.loads(response.read())["reason_code"] == "no_frames"


def test_any_other_path_is_not_found(served):
    response = get(served.live.port, "/")
    assert response.status == 404


def test_starting_twice_binds_once(served):
    port = served.live.port
    served.live.start()
    assert served.live.port == port


def test_a_port_that_is_taken_costs_live_video_and_nothing_else(harness, monkeypatch, caplog):
    harness.live.start()
    taken = harness.live.port
    other = LiveVideo(harness.controller, gate=lambda: None, on_change=lambda: None)
    monkeypatch.setattr(config, "VIDEO_PORT", taken)
    monkeypatch.setattr(live_module._Server, "allow_reuse_address", False)
    with caplog.at_level("ERROR"):
        other.start()
    assert other.port is None
    assert "live video unavailable" in caplog.text
    other.stop()


def test_a_session_already_over_between_frames_ends_without_waiting(tmp_path, monkeypatch):
    # The deadline is checked before every wait, not only on waking from one.
    monkeypatch.setattr(config, "VIDEO_MAX_SESSION_SEC", 30.0)
    monkeypatch.setattr(config, "CAMERA_IDLE_CLOSE_SEC", 0.0)
    camera = FakeCamera()
    controller = CameraController(camera, photos_dir=tmp_path / "p", scratch_dir=tmp_path / "s")
    ticks = iter([0.0, 31.0])
    live = LiveVideo(
        controller, gate=lambda: None, on_change=lambda: None, clock=lambda: next(ticks)
    )
    assert live.serve(lambda _chunk: None) == ENDED_SESSION
    assert controller.streaming is False
    controller.close()


def test_a_viewer_that_stops_reading_is_let_go(served, monkeypatch):
    # A phone asleep with the tab open: the socket stays open, nothing is read.
    import socket

    monkeypatch.setattr(live_module._Handler, "timeout", 0.2)
    sleeper = socket.create_connection(("127.0.0.1", served.live.port))
    sleeper.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    sleeper.sendall(b"GET /stream HTTP/1.1\r\nHost: x\r\n\r\n")
    try:
        assert wait_until(lambda: served.live.viewers == 1)
        big = b"\xff\xd8" + b"\0" * 1_000_000 + b"\xff\xd9"
        deadline = time.monotonic() + 10
        while served.live.viewers and time.monotonic() < deadline:
            served.camera.emit(big)
            time.sleep(0.01)
        assert served.live.viewers == 0
        assert served.controller.streaming is False
    finally:
        sleeper.close()
