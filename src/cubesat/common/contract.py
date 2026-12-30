"""The wire contract: every message a ground client can read or send, as data.

The dashboard lives in another repository (cubesat-groundstation) and speaks to
this satellite over MQTT and a little REST. Until 2026-12-06 the two sides
agreed by both being written carefully: the topics, the payload fields, the
profile and state names and the command vocabulary were spelled once in Python
and once again in TypeScript, and nothing failed when they drifted apart except
the satellite itself, on the desk.

This module is the satellite's half of fixing that. It states the contract as
JSON Schema (draft 2020-12), and two things keep it honest:

* **On this side, every payload a service publishes in the test suite is
  validated against it** (``tests/conftest.py``). A field added to a payload
  and not to the schema fails the suite; so does a schema promising a field no
  service sends.
* **On the other side,** ``python -m cubesat.contract`` writes the whole
  document — this module plus the topics, the enums and the command vocabulary
  — and each release carries it as ``contract.json``. The dashboard keeps a
  copy and tests its decoders and its console against it. The running
  satellite serves the same document at ``/api/contract``, so a dashboard can
  tell it is talking to a satellite newer than the one it was built against.

**Versioning.** ``CONTRACT_VERSION`` is semver for the wire, separate from the
package version. Removing or renaming a field, topic, enum value or command, or
changing a field's type, is a **major** change: an older dashboard would break.
Adding one is **minor**. Wording is a patch. Correcting a schema to admit a null
the services were already sending is minor too: the wire did not change, and a
reader that could not take the null was already broken.

What is deliberately not here: ``cubesat/host/command`` (OBC to HOSTD, root's
inbox, which no ground client may write and none needs to read) and the
heartbeat's role in liveness, which belongs to OBC. The heartbeat's *shape* is
here, because a bus monitor shows it.

The schemas are written as plain dicts through four helpers rather than as
classes, because the output *is* JSON Schema and a second spelling of it would
be one more thing to keep in step.
"""

from __future__ import annotations

from typing import Any

from cubesat.common.states import (
    START_COMMAND,
    START_RESUME,
    EndReason,
    MissionState,
    NetworkMode,
    Persistence,
    Profile,
)
from cubesat.common.topics import (
    KIND_MISSION,
    KIND_PHOTO,
    REASON_CAMERA,
    REASON_NOSPACE,
    REASON_STATE,
    RESULT_STATUSES,
    STATUS_ERROR,
    STATUS_SUCCESS,
)

#: Semver for the wire. See the module docstring for what bumps which part.
CONTRACT_VERSION = "1.4.0"

Schema = dict[str, Any]

# ── building blocks ─────────────────────────────────────────────────────────


def _t(kind: str, *, null: bool = False, **extra: Any) -> Schema:
    return {"type": [kind, "null"] if null else kind, **extra}


NUMBER = _t("number")
NUMBER_N = _t("number", null=True)
INTEGER = _t("integer")
INTEGER_N = _t("integer", null=True)
STRING = _t("string")
STRING_N = _t("string", null=True)
BOOLEAN = _t("boolean")
BOOLEAN_N = _t("boolean", null=True)


def enum(values: list[str], *, null: bool = False) -> Schema:
    return {"enum": [*values, None] if null else list(values)}


def obj(
    properties: dict[str, Schema],
    *,
    optional: tuple[str, ...] = (),
    null: bool = False,
    open_: bool = False,
) -> Schema:
    """An object with exactly these keys.

    Every key is required unless named in ``optional``: the satellite publishes
    a fixed key set with explicit nulls, so a missing key is a defect rather
    than a convention. ``open_`` lets keys outside the list through, for the
    few objects whose keys are data (unit names) or a copy of another topic.
    """
    schema: Schema = {
        "type": ["object", "null"] if null else "object",
        "properties": properties,
        "required": [key for key in properties if key not in optional],
    }
    if not open_:
        schema["additionalProperties"] = False
    return schema


def array(items: Schema) -> Schema:
    return {"type": "array", "items": items}


def _values(members: Any) -> list[str]:
    return [member.value for member in members]


PROFILES = _values(Profile)
MISSION_STATES = _values(MissionState)
#: ``unknown`` is what HOSTD reports when a mode was asked for and the command
#: that decides it failed — see ``hostd/network.py``.
NETWORK_MODES = [*_values(NetworkMode), "unknown"]
PERSISTENCE = _values(Persistence)
END_REASONS = _values(EndReason)
START_REASONS = [START_COMMAND, START_RESUME]
COMMAND_RESULTS = list(RESULT_STATUSES)

VECTOR3 = obj({"x": NUMBER, "y": NUMBER, "z": NUMBER}, null=True)
QUATERNION = obj({"w": NUMBER, "x": NUMBER, "y": NUMBER, "z": NUMBER}, null=True)
CALIBRATION = obj({"sys": INTEGER, "gyro": INTEGER, "accel": INTEGER, "mag": INTEGER}, null=True)
GNSS = obj(
    {
        "lat": NUMBER_N,
        "lon": NUMBER_N,
        "alt": NUMBER_N,
        "speed": NUMBER_N,
        "fix": BOOLEAN,
        "satellites": INTEGER,
    },
    null=True,
)
SYSTEM = obj(
    {
        "cpu_percent": NUMBER_N,
        "ram_percent": NUMBER_N,
        "disk_percent": NUMBER_N,
        "swap_percent": NUMBER_N,
        "uptime_seconds": NUMBER_N,
        "cpu_temperature": NUMBER_N,
    }
)

#: One row of the ``telemetry`` table: what ``cubesat/dhs/telemetry`` carries
#: under ``row`` and what ``/api/telemetry`` returns, so one schema for both.
TELEMETRY_ROW = obj(
    {
        "timestamp": STRING,
        "mission_id": INTEGER_N,
        "profile": STRING_N,
        "obc_state": STRING_N,
        "battery": NUMBER_N,
        "gauge_percent": NUMBER_N,
        "voltage": NUMBER_N,
        "voltage_rate": NUMBER_N,
        "charge_rate": NUMBER_N,
        # SQLite has no boolean: 0/1, or null when the reading was missing.
        "external_power": INTEGER_N,
        "roll": NUMBER_N,
        "pitch": NUMBER_N,
        "yaw": NUMBER_N,
        "quat_w": NUMBER_N,
        "quat_x": NUMBER_N,
        "quat_y": NUMBER_N,
        "quat_z": NUMBER_N,
        "accel_x": NUMBER_N,
        "accel_y": NUMBER_N,
        "accel_z": NUMBER_N,
        "gyro_x": NUMBER_N,
        "gyro_y": NUMBER_N,
        "gyro_z": NUMBER_N,
        "calib_status": STRING_N,
        "imu_temp": NUMBER_N,
        "lat": NUMBER_N,
        "lon": NUMBER_N,
        "alt": NUMBER_N,
        "speed": NUMBER_N,
        "fix": INTEGER_N,
        "satellites": INTEGER_N,
        "temperature": NUMBER_N,
        "humidity": NUMBER_N,
        "pressure": NUMBER_N,
        "light": NUMBER_N,
        "uv_index": NUMBER_N,
        "cpu_percent": NUMBER_N,
        "ram_percent": NUMBER_N,
        "disk_percent": NUMBER_N,
        "swap_percent": NUMBER_N,
        "uptime_seconds": NUMBER_N,
        "cpu_temperature": NUMBER_N,
    }
)

#: The same row as ``/api/telemetry`` returns it: the table's own ``id`` in
#: front, and ``raw_json`` — every input of the tick, verbatim — on rows read
#: back out of the database (the in-memory ring of a session that records
#: nothing has no such column).
REST_TELEMETRY_ROW = obj(
    {"id": INTEGER, **TELEMETRY_ROW["properties"], "raw_json": STRING_N},
    optional=("raw_json",),
)

#: One entry of ``/api/missions``: a row of the ``missions`` table.
MISSION = obj(
    {
        "id": INTEGER,
        "label": STRING_N,
        "profile": STRING,
        "started_at": STRING,
        "ended_at": STRING_N,
        "end_reason": enum(END_REASONS, null=True),
        "rows": INTEGER_N,
        "first_fix_at": STRING_N,
        "distance_m": NUMBER_N,
        "notes": STRING_N,
        "purged_at": STRING_N,
        "start_reason": enum(START_REASONS, null=True),
    }
)

#: Where a photograph was taken, with the age of the fix it came from.
PHOTO_POSITION = obj(
    {
        "lat": NUMBER_N,
        "lon": NUMBER_N,
        "alt": NUMBER_N,
        "speed": NUMBER_N,
        "fix": BOOLEAN,
        "satellites": INTEGER_N,
        "at": NUMBER_N,
    },
    null=True,
)
PHOTO_OVERLAY = obj(
    {
        "captured_at": STRING,
        "file": STRING,
        "width": INTEGER,
        "height": INTEGER,
        "mission_id": INTEGER_N,
        "mission_state": STRING_N,
        "position": PHOTO_POSITION,
        "timestamp": NUMBER,
    },
    null=True,
)

# ── one schema per topic ────────────────────────────────────────────────────

#: Keyed like ``TOPICS``. ``timestamp`` is the envelope every
#: ``Service.publish`` adds; it is listed per topic so a consumer reading one
#: schema needs no other.
PAYLOADS: dict[str, Schema] = {
    "host_status": obj(
        {
            "timestamp": NUMBER,
            "profile": enum(PROFILES, null=True),
            # What was asked for, verbatim — an unknown name included, which
            # is how a refused request is told from one never made.
            "profile_requested": STRING_N,
            "ttl_expires_at": NUMBER_N,
            # unit name -> systemd's own word for its state
            "units": {"type": "object", "additionalProperties": STRING},
            "network": obj(
                {
                    "mode": enum(NETWORK_MODES),
                    "ssid": STRING_N,
                    "clients": INTEGER_N,
                    "fallback": BOOLEAN,
                    # 1.2.0 (2026-12-06): the IPv4 address, where to point a
                    # browser. Null when unknown or the radio is off.
                    "address": STRING_N,
                }
            ),
            "governor": STRING_N,
            "errors": array(STRING),
            "boot": BOOLEAN,
            "previous": obj(
                {
                    "profile": STRING,
                    "written_at": NUMBER_N,
                    "ttl_expires_at": NUMBER_N,
                    "mission_label": STRING_N,
                    "resume_count": INTEGER,
                    "ended_by": STRING_N,
                },
                null=True,
            ),
        }
    ),
    "obc_status": obj(
        {
            "timestamp": NUMBER,
            "status": enum(MISSION_STATES),
            "profile": enum(PROFILES, null=True),
            "cadence_scale": NUMBER,
            "persistence": enum(PERSISTENCE),
            "mission_label": STRING_N,
            "mission_start_reason": enum(START_REASONS),
            "subsystems": obj({"watched": array(STRING), "lost": array(STRING)}),
            "boot": obj(
                {
                    "at": NUMBER,
                    "previous": STRING_N,
                    "resumed": BOOLEAN,
                    "reason": STRING_N,
                },
                null=True,
            ),
        }
    ),
    "eps_status": obj(
        {
            "timestamp": NUMBER,
            "voltage": NUMBER_N,
            "voltage_median": NUMBER_N,
            "battery_percent": NUMBER_N,
            "gauge_percent": NUMBER_N,
            "external_power": BOOLEAN_N,
            "voltage_rate": NUMBER_N,
            "charge_rate": NUMBER_N,
            "time_to_empty_sec": NUMBER_N,
            "time_to_full_sec": NUMBER_N,
        }
    ),
    "adcs_status": obj(
        {
            "timestamp": NUMBER,
            "roll": NUMBER_N,
            "pitch": NUMBER_N,
            "yaw": NUMBER_N,
            "quaternion": QUATERNION,
            "calib_status": CALIBRATION,
            "imu_temp": NUMBER_N,
            "accel_g": VECTOR3,
            "gyro_dps": VECTOR3,
            "gnss": GNSS,
        }
    ),
    "payload_status": obj(
        {
            "timestamp": NUMBER,
            "sensor": obj(
                {
                    "device": STRING,
                    "present": BOOLEAN_N,
                    "readings": INTEGER,
                    "last_read": NUMBER_N,
                }
            ),
            "camera": obj({"device": STRING, "present": BOOLEAN_N}),
            "storage": obj({"free_mb": NUMBER, "min_free_mb": NUMBER, "blocked": BOOLEAN}),
            "photo_dir": STRING,
            "mission_id": INTEGER_N,
            "mission_photos": obj(
                {
                    "active": BOOLEAN,
                    "frames": INTEGER,
                    "interval_sec": NUMBER_N,
                    "reason": STRING_N,
                }
            ),
            # Live video (1.1.0, 2026-12-06): whether the profile and the state
            # permit it now (null before the first status is computed), whether
            # anybody is watching, and how long one viewer may.
            "live_video": obj(
                {
                    "permitted": BOOLEAN_N,
                    "active": BOOLEAN,
                    "viewers": INTEGER,
                    "max_session_sec": NUMBER,
                }
            ),
        }
    ),
    "payload_data": obj(
        {
            "timestamp": NUMBER,
            "temperature": NUMBER_N,
            "humidity": NUMBER_N,
            "pressure": NUMBER_N,
            "light": NUMBER_N,
            "uv_index": NUMBER_N,
            "uv_raw": INTEGER_N,
        }
    ),
    # Three shapes on one retained topic: a take_photo answer carrying the
    # image, one frame of an open mission, and a refusal. An *empty* payload
    # is the fourth, and is not JSON: it clears the retained message.
    "payload_photo": {
        "anyOf": [
            obj(
                {
                    "timestamp": NUMBER,
                    "status": enum([STATUS_SUCCESS]),
                    "kind": enum([KIND_PHOTO, KIND_MISSION]),
                    "request_id": STRING_N,
                    "file": STRING,
                    "path": STRING,
                    "size_bytes": INTEGER,
                    "mission_id": INTEGER_N,
                    "sequence": INTEGER_N,
                    "overlay": PHOTO_OVERLAY,
                    "photo_base64": STRING,
                },
                optional=("request_id", "photo_base64"),
            ),
            obj(
                {
                    "timestamp": NUMBER,
                    "status": enum([STATUS_ERROR]),
                    "request_id": STRING_N,
                    "reason": STRING,
                    "reason_code": enum([REASON_STATE, REASON_NOSPACE, REASON_CAMERA]),
                }
            ),
        ]
    },
    "dhs_status": obj(
        {
            "timestamp": NUMBER,
            "recording": BOOLEAN,
            "database": STRING_N,
            "db_size_bytes": INTEGER_N,
            "rows": INTEGER_N,
            "last_write": NUMBER_N,
            "retention_days": INTEGER,
            "mission": obj(
                {"id": INTEGER, "label": STRING, "rows": INTEGER, "started_at": STRING},
                null=True,
            ),
            "attitude": obj({"written": INTEGER, "buffered": INTEGER, "min_interval_sec": NUMBER}),
            "radio": obj({"written": INTEGER, "buffered": INTEGER}),
            "photos": obj({"free_mb": NUMBER, "min_free_mb": NUMBER}),
            "last_delete": obj(
                {
                    "at": NUMBER,
                    "request_id": STRING_N,
                    "mission_id": INTEGER_N,
                    "ok": BOOLEAN,
                    "error": STRING_N,
                    "rows": INTEGER,
                    "attitude": INTEGER,
                    "radio": INTEGER,
                    "photos": INTEGER,
                    "bytes_reclaimed": INTEGER,
                },
                null=True,
            ),
        }
    ),
    "dhs_telemetry": obj({"timestamp": NUMBER, "row": TELEMETRY_ROW}),
    "comms_status": obj(
        {
            "timestamp": NUMBER,
            "beacon_enabled": BOOLEAN,
            "lora_listening": BOOLEAN,
            # Deprecated 2026-09-03, mirrored for the dashboard deployed on
            # 2026-09-02. Removing it is a major change of this contract.
            "lora_enabled": BOOLEAN,
            "command_channel": INTEGER,
            "last_uplink": NUMBER_N,
            "radio": obj({"present": BOOLEAN, "node": STRING_N, "region": STRING_N}),
        }
    ),
    # COMMS' answer to get_telemetry: its caches of the other topics, which
    # are copies of whatever those topics last said and so are left open here
    # — the schemas above are where their fields are fixed.
    "comms_data": obj(
        {
            "timestamp": NUMBER,
            "request_id": STRING_N,
            "profile": STRING_N,
            "obc_state": STRING_N,
            "mission_id": INTEGER_N,
            "eps": {"type": "object"},
            "adcs": {"type": "object"},
            "payload": {"type": "object"},
            "system": SYSTEM,
        }
    ),
    "comms_radio": {
        "anyOf": [
            obj(
                {
                    "timestamp": NUMBER,
                    "direction": enum(["rx"]),
                    "text": STRING,
                    "bytes": INTEGER,
                    "sender": STRING_N,
                    "snr": NUMBER_N,
                    "rssi": NUMBER_N,
                    "hops": INTEGER_N,
                }
            ),
            obj(
                {
                    "timestamp": NUMBER,
                    "direction": enum(["tx"]),
                    "kind": enum(["beacon", "ack", "down"]),
                    "text": STRING,
                    "bytes": INTEGER,
                    "sent": BOOLEAN,
                }
            ),
        ]
    },
    "heartbeat": obj({"timestamp": NUMBER, "service": STRING, "alive": BOOLEAN}),
    # 1.3.0 (2026-12-06): what became of a command. ``command`` is a string
    # rather than the vocabulary's enum so that an answer about a command this
    # dashboard has never heard of is still readable; ``service`` is the
    # answering service's own name (obc, hostd, payload, comms, dhs).
    # ``reason_code`` is a short machine word where one exists — PAYLOAD's
    # three refusal codes today — and null otherwise.
    "command_result": obj(
        {
            "timestamp": NUMBER,
            "request_id": STRING_N,
            "command": STRING,
            "service": STRING,
            "status": enum(COMMAND_RESULTS),
            "message": STRING,
            "reason_code": STRING_N,
        }
    ),
}

# ── the command vocabulary ──────────────────────────────────────────────────

#: Every command on ``cubesat/command``, with its parameters, who answers it,
#: and the compact lines that produce it. ``lines`` are run through
#: ``comms/compact.py`` when the document is built, so the JSON beside each one
#: is what the radio actually relays — not what this table believes. A command
#: with no lines has no radio path (``get_telemetry``: the answer is far past
#: 240 bytes; ``delete_mission``: deliberately, see CLAUDE.md). ``query`` marks
#: the verbs COMMS answers from its own caches: on the air, and over MQTT as the
#: message of a ``command_result``. A console may answer them from what it has.
COMMANDS: list[dict[str, Any]] = [
    {
        "command": "set_profile",
        "handler": "OBC",
        "params": obj(
            {
                "profile": enum(PROFILES),
                "ttl_minutes": INTEGER_N,
                "mission_label": STRING_N,
            },
            optional=("ttl_minutes", "mission_label"),
        ),
        "lines": ["profile ground", "profile flight", "profile maintenance"],
    },
    {"command": "safe_mode", "handler": "OBC", "lines": ["safe"]},
    {"command": "recover", "handler": "OBC", "lines": ["recover"]},
    {
        "command": "restart_service",
        "handler": "OBC relays, HOSTD executes",
        "params": obj({"service": STRING}),
        "lines": ["restart adcs", "restart payload", "restart dhs", "restart comms"],
    },
    {"command": "reboot", "handler": "OBC asks HOSTD", "lines": ["reboot"]},
    {
        "command": "take_photo",
        "handler": "PAYLOAD",
        "params": obj({"overlay": BOOLEAN}, optional=("overlay",)),
        "lines": ["photo"],
    },
    {
        "command": "set_comms_config",
        "handler": "COMMS",
        "params": obj(
            {"beacon_enabled": BOOLEAN, "lora_enabled": BOOLEAN},
            optional=("beacon_enabled", "lora_enabled"),
        ),
        "lines": ["beacon on", "beacon off"],
    },
    {"command": "ping", "handler": "COMMS", "query": True, "lines": ["ping"]},
    {"command": "get_position", "handler": "COMMS", "query": True, "lines": ["pos"]},
    {"command": "get_system", "handler": "COMMS", "query": True, "lines": ["sys"]},
    {"command": "get_environment", "handler": "COMMS", "query": True, "lines": ["env"]},
    {"command": "get_mission", "handler": "COMMS", "query": True, "lines": ["mission"]},
    {"command": "get_telemetry", "handler": "COMMS", "lines": []},
    {
        "command": "delete_mission",
        "handler": "DHS",
        "params": obj({"mission_id": INTEGER}),
        "lines": [],
    },
]

#: ``cubesat/command`` itself: one of the commands above, with its parameters.
COMMAND_ENVELOPE = obj(
    {
        "command": enum([entry["command"] for entry in COMMANDS]),
        "params": {"type": "object"},
        "request_id": STRING,
        "timestamp": NUMBER,
    },
    optional=("params", "request_id", "timestamp"),
)


def schema_for(topic_key: str) -> Schema:
    """The schema of one ``TOPICS`` key. A KeyError for a topic with none is
    deliberate: a topic added without a schema should fail the build."""
    if topic_key == "command":
        return COMMAND_ENVELOPE
    return PAYLOADS[topic_key]


# ── a validator for the subset used above ───────────────────────────────────


def validate(schema: Schema, value: Any, path: str = "$") -> list[str]:
    """Every way ``value`` breaks ``schema``, as readable lines; empty if none.

    Covers exactly the keywords this module writes — ``type``, ``enum``,
    ``properties``, ``required``, ``additionalProperties``, ``items`` and
    ``anyOf`` — so it needs no dependency, and a keyword added above without
    support here fails loudly instead of passing everything.
    """
    known = {"type", "enum", "properties", "required", "additionalProperties", "items", "anyOf"}
    unknown = set(schema) - known
    if unknown:
        raise ValueError(f"{path}: unsupported schema keywords {sorted(unknown)}")
    if "anyOf" in schema:
        attempts = [validate(option, value, path) for option in schema["anyOf"]]
        if any(not errors for errors in attempts):
            return []
        best = min(attempts, key=len)
        return [f"{path}: matches no allowed shape; closest: {'; '.join(best)}"]
    if "enum" in schema:
        return [] if value in schema["enum"] else [f"{path}: {value!r} not in {schema['enum']}"]
    errors: list[str] = []
    if "type" in schema:
        kinds = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_is(kind, value) for kind in kinds):
            return [f"{path}: {type(value).__name__} {value!r} is not {'/'.join(kinds)}"]
        if value is None:
            return []
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{path}: missing {key!r}")
        extra = schema.get("additionalProperties", True)
        for key, item in value.items():
            if key in properties:
                errors += validate(properties[key], item, f"{path}.{key}")
            elif extra is False:
                errors.append(f"{path}: unexpected {key!r}")
            elif isinstance(extra, dict):
                errors += validate(extra, item, f"{path}.{key}")
    if isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            errors += validate(schema["items"], item, f"{path}[{index}]")
    return errors


def _is(kind: str, value: Any) -> bool:
    if kind == "null":
        return value is None
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if kind == "string":
        return isinstance(value, str)
    if kind == "array":
        return isinstance(value, list)
    if kind == "object":
        return isinstance(value, dict)
    raise ValueError(f"unsupported type {kind!r}")
