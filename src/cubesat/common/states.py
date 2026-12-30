"""The shared vocabulary.

Every profile, state or reason that crosses a process boundary is one of these
enums, never a bare string. Eight services exchanging free-form strings over
MQTT is how ``"LOW_POWER"`` becomes ``"low_power"`` in one publisher and stops
matching everywhere else.

All of them subclass ``str`` so they serialise straight into JSON and compare
equal to the wire value, while still failing loudly on a typo at construction.
"""

from enum import Enum


class Profile(str, Enum):
    """Platform profile — what the Raspberry Pi is allowed to be. Chosen by a human.

    Three since 2026-12-04, when the Pi stopped hosting anything but the
    satellite. ``HOSTED``, ``DEMO`` and ``EXPO`` described *places* — a desk
    sharing the Pi with unrelated services, a desk with an audience, a hall with
    no network — and differed in what the unrelated services were doing and in
    which way the Wi-Fi went. With the unrelated services gone, what is left is
    one distinction: somebody is looking at the satellite (``GROUND``: dashboard,
    Wi-Fi joined or raised, nothing written to the card) or nobody is
    (``FLIGHT``: Wi-Fi off, the radio and the recorder doing the work).
    ``DIAG`` rehearsed ``FLIGHT`` into a second database and went with them: a
    short ``FLIGHT`` on the desk exercises the real recording path rather than a
    copy of it, and the archive's delete is what tidies it away afterwards.
    """

    GROUND = "GROUND"
    FLIGHT = "FLIGHT"
    MAINTENANCE = "MAINTENANCE"


class MissionState(str, Enum):
    """Mission state — the satellite's own activity level. Chosen by the satellite.

    There was a ``SCIENCE`` here, entered and left by ground command, and it was
    removed on 2026-09-02 because it had no content: every cadence row, the
    beacon interval, the camera permission and the recording rule were identical
    to ``NOMINAL``, so the two commands changed a label and nothing else. What it
    used to gate — whether telemetry was written at all — belongs to the profile
    now, and how often to the state, which is why nothing was left for it to do.
    Cadence and photo interval are configuration; the only state that changes
    them is ``LOW_POWER``, and that is the satellite's decision, not an
    operator's.
    """

    BOOT = "BOOT"
    STANDBY = "STANDBY"
    DEPLOY = "DEPLOY"
    NOMINAL = "NOMINAL"
    LOW_POWER = "LOW_POWER"
    SAFE = "SAFE"
    CRITICAL = "CRITICAL"


class MissionMode(str, Enum):
    """What a profile asks of the mission state machine."""

    ACTIVE = "active"  # bring the subsystems up: STANDBY -> DEPLOY -> NOMINAL
    STANDBY = "standby"  # platform only, no mission
    NONE = "none"  # not even the bus (MAINTENANCE)


class NetworkMode(str, Enum):
    CLIENT = "client"  # join a known network
    AP = "ap"  # be the network
    OFF = "off"  # radio down


class Persistence(str, Enum):
    NONE = "none"
    MISSION_DB = "mission_db"


class EndReason(str, Enum):
    """Why a mission stopped recording. ``INTERRUPTED`` is never written by the
    mission that ended — it is applied by DHS at the next startup to a mission
    that never got to close itself."""

    PROFILE_CHANGE = "profile_change"
    SHUTDOWN = "shutdown"
    BATTERY_CRITICAL = "battery_critical"
    INTERRUPTED = "interrupted"


#: States in which the payload camera may be used.
CAMERA_ALLOWED_STATES = frozenset({MissionState.NOMINAL})

#: States in which a mission is actively recording. A power-driven descent does
#: not stop the recording — the trip is still happening, and the reason the
#: battery is going down is exactly what a later reader wants to see.
RECORDING_STATES = frozenset(
    {MissionState.NOMINAL, MissionState.LOW_POWER, MissionState.SAFE}
)


#: What ``obc_status.mission_start_reason`` carries, and what DHS writes into
#: ``missions.start_reason``. Two values, and the pair is the point: a mission
#: that began as a resume is half of a trip whose other half is already in the
#: archive.
START_COMMAND = "command"
START_RESUME = "resume"
