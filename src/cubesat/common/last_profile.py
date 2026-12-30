"""The ``last-profile`` file: what the previous run was doing, as evidence.

Written by HOSTD after every profile application and read by exactly two
processes — HOSTD itself, once at start, and ``cubesat status``. OBC never opens
it: what it needs arrives on ``host_status``, because a service that runs
unprivileged should not be reading root's bookkeeping off the card.

**It answers *what*, never *whether*.** Restoring a profile because a file says
so is the trap ``docs/concept.md`` argues out at length: a satellite that hit
``CRITICAL`` on a trip and is plugged in at a desk hours later must come up on
the home network with SSH reachable. What makes reading it safe is that the
decision to resume is taken from a measurement — no mains at boot — and this
file only names the profile that measurement is allowed to restore. See
``obc/resume.py``.

**The format is JSON, and a bare profile name is still accepted.** Until
2026-09-03 the file held one line: ``FLIGHT``. A satellite upgraded in the field
has that file on its card, and the first thing the new build does with it is
read it — so the old spelling parses, with every other field absent. Writing is
always JSON.
"""

from __future__ import annotations

import contextlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: ``ended_by`` for a run a ground ``reboot`` ended.
ENDED_BY_REBOOT = "reboot"


@dataclass(frozen=True)
class PreviousRun:
    """What the file says about the run before this one."""

    #: The profile name as written. Deliberately a string and not a ``Profile``:
    #: a file naming a profile this build no longer defines must parse and be
    #: refused by the caller, not raise while being read.
    profile: str | None = None
    #: Wall clock, when the file was last written.
    written_at: float | None = None
    #: The absolute moment that profile was due to expire, if it had a TTL. This
    #: is what lets a resumed trip serve out the remainder of its strap instead
    #: of starting a fresh one.
    ttl_expires_at: float | None = None
    #: The label the mission was running under, so a trip interrupted by a reset
    #: reads as one journey in two parts.
    mission_label: str | None = None
    #: How many resumes have been taken in a row without a session living long
    #: enough to count as a flight. The boot-loop fence.
    resume_count: int = 0
    #: How the run ended, when it ended on purpose. ``ENDED_BY_REBOOT`` is the only
    #: value written today (2026-12-04): a ``reboot`` from the ground is a
    #: decision, not an interruption, and a ``FLIGHT`` that resumed itself after
    #: one would be the satellite overruling the person who just asked for
    #: ``GROUND``. Absent means what it always meant — nobody said, so the run
    #: may have been cut short.
    ended_by: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "written_at": self.written_at,
            "ttl_expires_at": self.ttl_expires_at,
            "mission_label": self.mission_label,
            "resume_count": self.resume_count,
            "ended_by": self.ended_by,
        }


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def parse(text: str) -> PreviousRun | None:
    """Read the file's contents. ``None`` when it says nothing usable.

    Every field is validated separately and a bad one is dropped rather than
    failing the parse: this file is written on the way out of a run that may
    have been cut short mid-write, and half of it is still worth more than none
    of it.
    """
    text = text.strip()
    if not text:
        return None
    try:
        raw = json.loads(text)
    except json.JSONDecodeError:
        # The pre-2026-09-03 spelling: the profile name and nothing else.
        return PreviousRun(profile=text.splitlines()[0].strip() or None)
    if not isinstance(raw, dict):
        return None
    count = raw.get("resume_count")
    return PreviousRun(
        profile=_text(raw.get("profile")),
        written_at=_number(raw.get("written_at")),
        ttl_expires_at=_number(raw.get("ttl_expires_at")),
        mission_label=_text(raw.get("mission_label")),
        resume_count=int(count) if isinstance(count, int) and not isinstance(count, bool) else 0,
        ended_by=_text(raw.get("ended_by")),
    )


def read(path: Path) -> PreviousRun | None:
    """Read the file at ``path``. ``None`` if it is missing or unreadable.

    ``ValueError`` as well as ``OSError``: a card that corrupted the file into
    bytes that are not UTF-8 raises ``UnicodeDecodeError``, and HOSTD reads this
    in ``on_start`` — a reason to raise there is a HOSTD that crash-loops without
    ever applying a profile, over a file that is only evidence.
    """
    try:
        return parse(path.read_text())
    except (OSError, ValueError):
        return None


def write(path: Path, previous: PreviousRun) -> None:
    """Write the file atomically. Raises ``OSError``, which the caller reports.

    A temporary file beside it, flushed to the card, then renamed over it: a
    brownout mid-write — which is the very event this file exists to describe —
    then leaves either the old record or the new one, never an empty file.
    ``O_NOFOLLOW`` and ``O_EXCL`` on the temporary name refuse to write through
    anything planted there; the directory is root-only, so nothing should be,
    and this is what makes that a property rather than an assumption.
    """
    text = json.dumps(previous.as_dict(), sort_keys=True) + "\n"
    temporary = path.with_name(f".{path.name}.tmp")
    with contextlib.suppress(FileNotFoundError):
        temporary.unlink()
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            temporary.unlink()
        raise
