"""Hardware contracts — the seam that lets the whole stack run on a laptop.

These are ``typing.Protocol`` definitions, not base classes: a driver inherits
nothing and imports nothing from here, and a test fake is any object with the
right methods. mypy catches a mismatch; nothing has to be registered anywhere.

Every device also answers ``probe()``. That is what the ``DEPLOY`` self-test
uses to sweep the bus before declaring the satellite ready, instead of finding
out mid-mission that a sensor never answered.

The reading types are frozen dataclasses rather than dicts so that a renamed
field is a type error at the point of use, not a silent ``None`` in a database
column three services away.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class Vector3:
    x: float
    y: float
    z: float


@dataclass(frozen=True)
class Quaternion:
    w: float
    x: float
    y: float
    z: float


@dataclass(frozen=True)
class Calibration:
    """BNO055 calibration status, 0–3 per subsystem.

    Worth carrying all the way into telemetry: an uncalibrated magnetometer
    reports a confident heading that is simply wrong, and without this field
    there is no way to tell that from a good one.
    """

    sys: int
    gyro: int
    accel: int
    mag: int

    #: The value a field reaches when that subsystem is fully calibrated.
    FULL = 3

    @property
    def heading_usable(self) -> bool:
        """Whether the fused heading means anything yet.

        Nothing softer than full magnetometer calibration will do. Below it the
        BNO055 does not report a *poor* heading, it reports a constant —
        typically 0.00 — so a threshold of "2 is probably close enough" would
        pass a value that is not an estimate of anything.
        """
        return self.mag >= self.FULL


@dataclass(frozen=True)
class Attitude:
    roll: float
    pitch: float
    #: None until the magnetometer is fully calibrated. Roll and pitch do not
    #: depend on it and stay valid throughout; the heading does not exist yet,
    #: and publishing the sensor's placeholder constant instead would be
    #: indistinguishable downstream from a real measurement.
    yaw: float | None
    quaternion: Quaternion
    accel_g: Vector3
    gyro_dps: Vector3
    temperature: float | None
    calibration: Calibration

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Position:
    """A GNSS reading.

    ``fix`` false means the other fields are the last known values, or None if
    there has never been a fix. Position is never allowed to block a poll loop:
    a stale answer now beats a fresh answer after the cadence has slipped.
    """

    lat: float | None
    lon: float | None
    alt: float | None
    speed: float | None
    fix: bool
    satellites: int

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Environment:
    temperature: float
    humidity: float
    pressure: float
    light: float
    #: None while the board revision is unknown.
    #:
    #: The SEN0501 exposes one raw UV register that two board revisions read
    #: with different formulas, and they do not disagree slightly: at raw 14 the
    #: V1.0 formula gives 0.00 and the V3.0 one 84.35. Publishing either without
    #: knowing which board this is would be inventing a measurement — so the raw
    #: count is published instead and the index is withheld, the same way a
    #: heading is withheld before the magnetometer is calibrated.
    uv_index: float | None
    #: Always present: the register as read, so an unresolved index is still a
    #: recorded observation rather than a gap in the data.
    uv_raw: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Power:
    #: The terminal voltage, and the only quantity here a driver is required to
    #: report. Every power decision in the satellite is taken on it — see
    #: ``obc/power_policy.py`` — because it is the one this hardware measures.
    voltage: float
    external_power: bool
    #: The gauge's *own* state of charge, as it reports it, or None for hardware
    #: that has no such register.
    #:
    #: Raw observation, published beside the derived percentage rather than
    #: instead of it, and believed by nothing. On the X728 this is a MAX17040/41
    #: reconstruction from an internal model with no current sense behind it, and
    #: it was measured falling at 8–10 %/h on mains with the voltage flat
    #: (2026-09-03). It is kept because a wrong number recorded next to the right
    #: one is evidence — it is how the curve in ``common/battery.py`` will be
    #: shown to be better than the model — and because deleting the raw reading
    #: would leave nothing to compare against if this gauge starts lying
    #: differently.
    gauge_percent: float | None = None
    #: Signed charge rate in percent per hour: positive charging, negative
    #: draining. A driver fills this only if its gauge measures it; the X728's
    #: MAX17040/41 does not, so the driver leaves it None and EPS derives one
    #: from the voltage slope through the pack curve. None on the wire means
    #: "not known yet".
    charge_rate: float | None = None
    #: Signed slope of the terminal voltage in **millivolts per hour**, fitted by
    #: EPS to the same window. Always derived, never read from a register.
    #:
    #: It exists because ``charge_rate`` turned out not to measure what its name
    #: says on this hardware. This gauge reports no current at all: its state of
    #: charge is a model, and on 2026-09-03 that model was measured drifting
    #: downwards at 8–10 %/h **while the satellite sat on mains with the charge
    #: LEDs lit and the terminal voltage flat to the millivolt**. A rate fitted
    #: to a drifting model is a plausible wrong number, and it walked the power
    #: policy towards CRITICAL on a desk. Voltage is the quantity the gauge does
    #: measure directly, and it separates the two regimes by a factor of ten —
    #: see ``docs/hardware-x728-ups-hat.md`` and ``obc/power_policy.py``.
    #:
    #: Since 2026-09-04 it is the **only** slope the policy consults, and the
    #: published ``charge_rate`` is derived from it rather than fitted
    #: independently. The two-slope test that briefly stood between them is gone
    #: because it stopped being two tests: once the percentage is a function of
    #: the voltage, so is its slope.
    voltage_rate: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Photo:
    path: Path
    width: int
    height: int
    taken_at: float


#: Meshtastic's per-message ceiling. Lives beside the protocol rather than in
#: each implementation: a limit duplicated across a driver, a mock and a payload
#: builder is a limit that will eventually disagree with itself.
MAX_RADIO_MESSAGE_BYTES = 240


@dataclass(frozen=True)
class RadioMessage:
    """One inbound text message, with what the radio observed about the link.

    Every link field is optional and None when the node did not report it —
    withheld rather than substituted, like every other reading in this project.
    **None of them is guaranteed**: ``rssi`` was long the sometimes-absent one
    and ``snr`` the reliable one, until a relayed chat packet on 2026-09-02
    arrived with ``rxSnr`` missing and ``rxRssi`` present — the exact opposite —
    and two others arrived with no ``fromId`` at all. Nothing downstream may
    assume any of the four is populated.

    ``channel`` is the exception and is not optional, because it is the one
    thing the uplink filter has to decide on. See its comment.
    """

    text: str
    sender: str | None = None
    snr: float | None = None
    rssi: float | None = None
    #: Mesh hops this packet took to arrive: 0 means heard directly.
    hops: int | None = None
    #: The Meshtastic channel index the message arrived on. 0 is the primary,
    #: which on this node is the stock public one; the private ``CubeSat``
    #: channel is ``config.LORA_CHANNEL_INDEX``, and COMMS accepts commands from
    #: that channel and no other (``comms/service.py`` → ``_collect_uplink``).
    #:
    #: Deliberately an int with a default rather than ``int | None``: a driver
    #: that cannot establish the channel reports the primary, so an
    #: unestablished channel is refused like any other foreign one instead of
    #: becoming a third case somebody has to remember to handle.
    channel: int = 0


@runtime_checkable
class Device(Protocol):
    def probe(self) -> bool:
        """True if the device answers. Used by the DEPLOY self-test."""
        ...


class Imu(Device, Protocol):
    def read(self) -> Attitude: ...


class Gnss(Device, Protocol):
    def read(self) -> Position: ...


class EnvironmentSensor(Device, Protocol):
    def read(self) -> Environment: ...


class PowerMonitor(Device, Protocol):
    def read(self) -> Power: ...


class Camera(Device, Protocol):
    def capture(self, path: Path, *, overlay: str | None = None) -> Photo: ...
    def start_stream(self, on_frame: Callable[[bytes], None]) -> None:
        """Start encoding video; ``on_frame`` gets one complete JPEG per frame.

        Called from the encoder's own thread. A ``capture`` while streaming must
        still work: the driver pauses the stream for the still and resumes it.
        """
        ...

    def stop_stream(self) -> None:
        """Stop encoding. Idempotent. The camera may stay open; ``close`` closes it."""
        ...

    def close(self) -> None: ...


class Radio(Device, Protocol):
    def send(self, payload: str) -> None: ...
    def poll(self) -> list[RadioMessage]:
        """Return messages received since the last call. Never blocks."""
        ...

    def close(self) -> None: ...
