"""The contract document: ``common/contract.py`` plus everything it refers to.

Its own package rather than a function in ``common/contract.py`` because it
needs ``comms/compact.py``, and ``common`` imports nothing from a service.

The command lines are *translated*, not copied: each one goes through the same
``translate`` COMMS runs on an uplink, and the JSON it produces is what lands in
the document. A line the radio would refuse fails the build instead of shipping
as a promise.
"""

from __future__ import annotations

import json
from importlib import metadata
from typing import Any

from cubesat.common import contract
from cubesat.common.topics import RETAINED, TOPICS
from cubesat.comms.compact import translate

#: The topics a ground client never sees: root's inbox. See ``common/contract.py``.
INTERNAL_TOPICS = frozenset({"host_command"})


def build() -> dict[str, Any]:
    return {
        "contract_version": contract.CONTRACT_VERSION,
        "satellite_version": _package_version(),
        "topics": {
            key: {
                "topic": topic,
                "retained": topic in RETAINED,
                "schema": contract.schema_for(key),
            }
            for key, topic in TOPICS.items()
            if key not in INTERNAL_TOPICS
        },
        "enums": {
            "profiles": contract.PROFILES,
            "mission_states": contract.MISSION_STATES,
            "network_modes": contract.NETWORK_MODES,
            "persistence": contract.PERSISTENCE,
            "end_reasons": contract.END_REASONS,
            "start_reasons": contract.START_REASONS,
            "command_results": contract.COMMAND_RESULTS,
        },
        "commands": [_command(entry) for entry in contract.COMMANDS],
        "rest": {
            "telemetry_row": contract.REST_TELEMETRY_ROW,
            "mission": contract.MISSION,
        },
    }


def dumps() -> str:
    return json.dumps(build(), indent=2, sort_keys=False) + "\n"


def _command(entry: dict[str, Any]) -> dict[str, Any]:
    lines = []
    for line in entry["lines"]:
        compact = translate(line)
        if compact is None:
            raise ValueError(f"contract line {line!r} is not something the radio accepts")
        body = json.loads(compact.json)
        if body["command"] != entry["command"]:
            raise ValueError(f"contract line {line!r} is {body['command']}, not {entry['command']}")
        lines.append({"line": line, "json": body})
    return {
        "command": entry["command"],
        "handler": entry["handler"],
        "params": entry.get("params"),
        "query": bool(entry.get("query", False)),
        "radio": bool(lines),
        "lines": lines,
    }


def _package_version() -> str:
    try:
        return metadata.version("cubesat-sim")
    except metadata.PackageNotFoundError:  # pragma: no cover - only outside an install
        return "unknown"
