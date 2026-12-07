"""The Meshtastic channel: a radio that cannot take the service down with it.

``MeshChannel`` wraps the ``Radio`` the HAL hands over and makes it unable to
hurt the service: a radio that is unplugged, a board in a boot loop or a library
raising something nobody has seen before costs a beacon, never the process.
Everything below catches broadly and on purpose — COMMS is the only way back
into a satellite in ``FLIGHT``, and a link service that exits on a bad packet
has removed the recovery path it exists to provide.

There was a second half here until 2026-09-03: ``uplink_command``, a JSON shape
check that let a hand-composed command be relayed off the air byte for byte. It
went with the JSON uplink itself. **The radio vocabulary is now the compact
table in ``compact.py`` and nothing else** — one parser for the air instead of
two, so there is no second opinion about what a command is, and no shape check
here for the compact table to drift away from.

Which traffic is even considered is decided earlier still, in ``service.py`` →
``_refuse_uplink``: only the private ``CubeSat`` channel is acted on. That rule
is COMMS' policy and deliberately not this module's — nothing here looks at the
mesh channel at all.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from cubesat.hal.interfaces import Radio, RadioMessage

#: How long to wait before each further attempt to reopen a radio that is not
#: answering, in order; the last value repeats. Short at first, because the
#: common cause is a Heltec still booting when COMMS started; long later, so a
#: board that is genuinely gone costs a log line every few minutes, not a flood.
REOPEN_BACKOFF_SEC = (10.0, 30.0, 60.0, 300.0)


class MeshChannel:
    """The radio, with every way it can fail turned into a return value."""

    def __init__(
        self,
        radio: Radio,
        log: logging.Logger,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._radio = radio
        self._log = log
        self._clock = clock
        #: Whether the node last answered. Reported in ``comms_status``, which is
        #: OBC's evidence during DEPLOY that the radio is really there.
        self.present = False
        self._failed_reopens = 0
        self._next_reopen = 0.0

    def revive(self) -> None:
        """Reopen the radio if it is not answering and the backoff allows.

        Added 2026-12-04, from review. The interface used to be opened by the
        probe at start and by a send, and never otherwise: a Heltec that was
        still booting during COMMS' first seconds left a satellite that never
        received an uplink in any profile without a scheduled beacon — ``GROUND``
        among them — and a send failure left a dead handle in place until COMMS
        restarted, which nothing but the dead radio could have asked for. Closed
        first, so a stale interface is dropped rather than reused.
        """
        if self.present:
            self._failed_reopens = 0
            return
        now = self._clock()
        if now < self._next_reopen:
            return
        self.close()
        if self.open():
            self._failed_reopens = 0
            return
        delay = REOPEN_BACKOFF_SEC[min(self._failed_reopens, len(REOPEN_BACKOFF_SEC) - 1)]
        self._failed_reopens += 1
        self._next_reopen = now + delay

    def open(self) -> bool:
        """Probe the node and remember the answer."""
        try:
            self.present = bool(self._radio.probe())
        except Exception:
            # A driver may raise rather than return False; either way the answer
            # to "is it there?" is no, and COMMS still comes up. The API channel
            # may well be the working one.
            self._log.exception("the radio probe failed")
            self.present = False
        if self.present:
            self._log.info("the Meshtastic node answered")
        else:
            self._log.error("the Meshtastic node is not answering; LoRa is unavailable")
        return self.present

    def send(self, text: str) -> bool:
        """Transmit one message. False means it did not go out.

        A failure marks the node absent, so the retained ``comms_status`` stops
        claiming a working radio the moment one stops working — rather than at
        the next restart, which on a satellite in a backpack is never.
        """
        try:
            self._radio.send(text)
        except Exception:
            self._log.exception("LoRa transmit failed")
            self.present = False
            return False
        self.present = True
        return True

    def receive(self) -> list[RadioMessage]:
        """Everything the node has taken in since the last call."""
        try:
            return list(self._radio.poll())
        except Exception:
            self._log.exception("reading the radio inbox failed")
            self.present = False
            return []

    def close(self) -> None:
        try:
            self._radio.close()
        except Exception:
            self._log.exception("closing the radio failed")

    def describe(self) -> dict[str, Any]:
        """The ``radio`` object in ``comms_status``.

        ``node`` and ``region`` are read off the driver with ``getattr`` because
        they are not part of the ``Radio`` protocol — they are two strings for an
        operator to look at, not a capability anything depends on, and requiring
        every implementation to carry them would put display fields into a
        hardware contract. The mock has neither, and reports null for both.
        """
        return {
            "present": self.present,
            "node": getattr(self._radio, "node_id", None),
            # UNSET is the most common reason a board that flashed cleanly
            # transmits nothing, so it is worth having on the status topic.
            "region": getattr(self._radio, "region", None),
        }
