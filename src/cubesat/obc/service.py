"""OBC — the On-Board Computer. The head, with no hands.

OBC owns both state machines, decides what the platform should look like, and
publishes that intent. It never touches the host: switching a profile means
``systemctl``, ``nmcli``, the CPU governor and ``poweroff``, all of which need
root, and flight software does not get root. HOSTD executes; OBC decides. The
consequence worth having is that every decision in this file is testable on a
laptop with no privileges and no hardware.

This module is wiring. The decisions live next door and are unit-tested there:

    mission_machine.py   the legal moves between mission states
    profile_machine.py   request a profile, reconcile what HOSTD achieved
    power_policy.py      what a pack voltage means, in one place
    deploy.py            the bring-up self-test
    health.py            who is still alive
    commands.py          parsing what the ground sent

OBC publishes the mission state, so it deliberately does not absorb it: with
``track_mission_state`` left on, the base class would feed OBC's own retained
status back into it and the machine would be reading its own output.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from cubesat.common import config
from cubesat.common import profiles as profiles_module
from cubesat.common.profiles import ProfileConfig
from cubesat.common.service import Service
from cubesat.common.states import EndReason, MissionMode, MissionState, Persistence, Profile
from cubesat.common.topics import (
    RESULT_ACCEPTED,
    RESULT_DONE,
    RESULT_REFUSED,
    TOPICS,
)
from cubesat.hal import i2c
from cubesat.obc import commands, deploy, mission_machine, power_policy
from cubesat.obc import resume as resume_rule
from cubesat.obc.health import HealthMonitor
from cubesat.obc.profile_machine import ProfileMachine, ProfileUpdate

#: How long CRITICAL waits for DHS to close its mission before powering off.
#:
#: A bound, not a handshake: a profile with no persistence never started DHS at
#: all, and hanging until a service that was never launched answers would leave
#: the Pi running under the CRITICAL voltage — the exact situation the state
#: exists to get out of before the SD card pays for it.
CRITICAL_FLUSH_GRACE_SEC = 10.0

#: Asked of HOSTD on entering LOW_POWER. The way back out is the active profile's
#: own ``power.governor``, never a second hardcoded name here — FLIGHT already
#: runs `powersave` nominally, and a profile may as well run `performance`.
LOW_POWER_GOVERNOR = "powersave"

#: How long a ground ``reboot`` waits before OBC asks HOSTD for it. Long enough
#: for COMMS to transmit its answer — it schedules a ``reboot`` reply with no
#: delay, in the same wake that relayed the command, and a 240-byte Meshtastic
#: packet is on the air in well under a second at MEDIUM_FAST — and long enough
#: for a dashboard to show the command was accepted. Short enough that whoever
#: sent it is still watching. A reboot that took the answer down with it would
#: be indistinguishable, from a phone in a field, from a command that never
#: arrived.
REBOOT_DELAY_SEC = 15.0

#: How old an ``eps_status`` may be and still count as this boot's evidence of
#: mains for a resume. Generous against EPS' slowest cadence, short against a
#: reset: a retained reading older than this was measured by the run that died.
EPS_EVIDENCE_MAX_AGE_SEC = 90.0

#: Which service a status message is evidence for during DEPLOY. Built from the
#: table in deploy.py so the two cannot drift apart.
REPORTER_FOR_TOPIC: dict[str, str] = {
    TOPICS[key]: service for service, key in deploy.REPORT_TOPICS.items()
}


class ObcService(Service):
    name = "obc"
    cadence_key = "obc"
    #: See the module docstring: OBC publishes the mission state.
    track_mission_state = False
    #: The mission services' own status topics are here because DEPLOY's evidence
    #: is a status message, not a heartbeat — see deploy.py. Parsing adcs_status
    #: at 2 Hz costs microseconds on a Pi 4; a bring-up that passes with a dead
    #: sensor costs a demonstration.
    subscriptions = (
        "command",
        "eps_status",
        "host_status",
        "heartbeat",
        "adcs_status",
        "payload_status",
        "dhs_status",
        "comms_status",
    )

    def __init__(
        self,
        profiles: ProfileConfig | None = None,
        *,
        bus: i2c.I2CBus | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__()
        self._profiles = profiles if profiles is not None else profiles_module.load()
        self._clock = clock
        #: Wall clock, for the two facts that cross a process boundary: a TTL
        #: deadline and the moment this run began. Monotonic time means nothing
        #: to another process, and the DS1307 keeps this honest with no network.
        self._wall_clock = wall_clock
        self._bus = bus
        # Messages arrive on paho's network thread while tick() runs on the main
        # one. Both move the state machine, so every decision below is taken
        # under one lock — two threads racing a transition is how a satellite
        # ends up publishing SAFE and then NOMINAL out of order.
        self._lock = threading.RLock()

        self.mission = mission_machine.MissionMachine(on_change=self._on_state_change)
        # Not `self.profile`: the base class already owns that name for the
        # active Profile enum, and shadowing it with a machine of a different
        # type is a collision waiting for the first line of shared code that
        # reads it. OBC does not absorb its own status, so nothing breaks today —
        # which is exactly why it would go unnoticed.
        self.profile_machine = ProfileMachine(
            self._profiles,
            self._request_apply,
            clock=clock,
            wall_clock=wall_clock,
            log=self.log,
        )
        self.health = HealthMonitor(clock=clock, log=self.log)
        self._deploy: deploy.DeploySelfTest | None = None
        #: Set when SAFE was entered for something charging the battery will not
        #: fix — a ground command, or a subsystem that stopped answering.
        self._fault_latched = False
        #: Last known DHS recording flag; None until DHS says anything.
        self._dhs_recording: bool | None = None
        #: Whether OBC has asked HOSTD to drop the CPU governor for LOW_POWER.
        self._governor_lowered = False
        self._flushed = threading.Event()
        self._flush_thread: threading.Thread | None = None
        #: A ground ``reboot`` waiting out ``REBOOT_DELAY_SEC``. One at a time: a
        #: second request while one is pending changes nothing.
        self._reboot_timer: threading.Timer | None = None
        #: The last eps_status seen, for a resume weighed after it arrived.
        self._last_eps: dict[str, Any] | None = None
        #: The trip a reset interrupted, waiting on a mains reading to confirm
        #: it — see resume.py. None once the question has been answered, one way
        #: or the other, so the whole rule runs at most once per boot.
        self._resume: resume_rule.Candidate | None = None
        #: When the wait for that reading began, monotonic. A missing
        #: measurement is not a measurement of no mains, so the wait is bounded.
        self._resume_since: float | None = None
        #: Set once a resume has been requested: when this monotonic moment
        #: passes, the session has lived long enough to stop counting as a boot
        #: loop and HOSTD is told to clear the count.
        self._settle_at: float | None = None
        #: What this boot decided, published on obc_status so COMMS can say it
        #: on the radio and a dashboard can show it. Kept for the session: it
        #: describes how this run began, which does not stop being true.
        self._boot_report: dict[str, Any] | None = None

    # ── lifecycle ───────────────────────────────────────────────────────────

    def on_start(self) -> None:
        with self._lock:
            # EPS is watched from the outset: it runs in every profile, and it is
            # the only source of the telemetry that drives CRITICAL.
            self.health.watch(())
            # Nothing is self-tested here. DEPLOY is the self-test, and it can
            # only run once a profile has said which hardware this run should
            # have — which OBC learns from the retained host_status, not from a
            # file of its own.
            self.mission.fire(mission_machine.BOOT_COMPLETE)

    def tick(self) -> None:
        with self._lock:
            self._publish_status()
            self.profile_machine.request_default_on_expiry()
            self._expire_resume_wait()
            self._settle_resume()
            self._reconcile()

    # ── inbound ─────────────────────────────────────────────────────────────

    def on_message(self, topic: str, data: dict[str, Any]) -> None:
        with self._lock:
            if topic == TOPICS["command"]:
                self._on_command(data)
            elif topic == TOPICS["eps_status"]:
                self._on_eps_status(data)
            elif topic == TOPICS["host_status"]:
                self._on_host_status(data)
            elif topic == TOPICS["heartbeat"]:
                self._on_heartbeat(data)
            elif topic == TOPICS["dhs_status"]:
                self._on_dhs_status(data)
            elif topic == TOPICS["adcs_status"]:
                self._on_adcs_status(data)
            self._note_report(topic)
            # Reconciling on every inbound message, not only on the tick: OBC's
            # own cadence is 30 s, and a DEPLOY verdict or a lost subsystem
            # should not wait that long when the evidence has already arrived.
            self._reconcile()

    def _on_command(self, data: dict[str, Any]) -> None:
        command = commands.parse(data)
        if command is None:
            # PAYLOAD's and COMMS' commands share this topic. Not ours, not a
            # problem — see commands.py.
            return
        if command.request_id is None:
            # A command with no id — from the radio, or a bare mosquitto_pub —
            # gets one here, so the two answers a relayed command produces
            # (OBC's ``accepted``, then HOSTD's outcome) can still be told to
            # belong together by whoever is watching cubesat/command/result.
            command = replace(command, request_id=f"obc-{uuid.uuid4().hex[:8]}")
        self.log.info("command %s (request_id=%s)", command.name, command.request_id)
        if command.name == commands.SET_PROFILE:
            self._set_profile(command)
        elif command.name == commands.SAFE_MODE:
            self._ground_safe(command)
        elif command.name == commands.RESTART_SERVICE:
            self._restart_service(command)
        elif command.name == commands.REBOOT:
            self._reboot(command)
        else:
            self._ground_recover(command)

    def _answer(self, command: commands.Command, status: str, message: str) -> None:
        self.report(command.name, command.request_id, status, message)

    def _set_profile(self, command: commands.Command) -> None:
        request = commands.profile_request(command)
        if request is None:
            self.log.error("set_profile without a usable profile name: %r", command.params)
            self._answer(command, RESULT_REFUSED, "set_profile needs a profile name")
            return
        sent = self.profile_machine.request(
            request.profile,
            ttl_minutes=request.ttl_minutes,
            mission_label=request.mission_label,
            request_id=command.request_id,
        )
        if not sent:
            self._answer(
                command, RESULT_REFUSED, self.profile_machine.refusal or "profile refused"
            )
            return
        self._answer(
            command, RESULT_ACCEPTED, f"asking HOSTD for {str(request.profile).upper()}"
        )

    def _ground_safe(self, command: commands.Command) -> None:
        before = self.mission.state
        if self._enter_safe("ground command", latch=True):
            self._answer(
                command, RESULT_DONE, f"mission state {before.value} → {self.mission.state.value}"
            )
        elif before is MissionState.SAFE:
            # What was asked for already holds, and the latch is now set too.
            self._answer(command, RESULT_DONE, "already in SAFE; latched until recover")
        else:
            self._answer(command, RESULT_REFUSED, f"SAFE is not reachable from {before.value}")

    def _ground_recover(self, command: commands.Command) -> None:
        before = self.mission.state
        if self._recover():
            self._answer(
                command, RESULT_DONE, f"mission state {before.value} → {self.mission.state.value}"
            )
        else:
            self._answer(command, RESULT_REFUSED, f"nothing to recover from in {before.value}")

    def _restart_service(self, command: commands.Command) -> None:
        """Relay a restart to HOSTD, which owns both the privilege and the fence.

        OBC adds no check of its own here, and that is deliberate: which services
        exist is `KNOWN_SERVICES`, which units may be touched is the allowlist,
        and both live on HOSTD's side. A second copy of either would be a second
        thing to keep in step — and the one that gets forgotten is always the one
        that mattered.

        What OBC does add is the privilege boundary itself. `cubesat/host/command`
        is root's inbox and the browser ACL denies it, so a ground client cannot
        ask HOSTD directly; it asks here, on the topic every other command uses.

        And it adds the one thing only OBC knows: that the departure about to
        arrive was asked for. The restarted service says goodbye on its way out,
        `_check_health` read that as a lost subsystem and latched `SAFE` until a
        ground `recover` — which defeated the command's whole purpose, restarting
        one service without taking the dashboard from a room (found on the
        hardware, 2026-09-01). `health.expect_restart` waives that one goodbye for
        one loss grace. It is armed **before** the relay because the goodbye can
        arrive ahead of anything HOSTD says back, which is the race itself.
        """
        request = commands.restart_request(command)
        if request is None:
            self.log.error("restart_service without a service name: %r", command.params)
            self._answer(command, RESULT_REFUSED, "restart_service needs a service name")
            return
        self.health.expect_restart(request.service)
        self.log.info(
            "relaying restart of %s to HOSTD (request_id=%s)", request.service, command.request_id
        )
        self.publish(
            "host_command",
            qos=1,
            action="restart_service",
            request_id=command.request_id,
            params={"service": request.service},
        )
        self._answer(command, RESULT_ACCEPTED, f"asking HOSTD to restart {request.service}")

    def _reboot(self, command: commands.Command) -> None:
        """Ask HOSTD to restart the host, ``REBOOT_DELAY_SEC`` from now.

        No fence, and that is chosen: whoever can send this can already send
        ``profile flight``, which takes the Wi-Fi away for ten hours — a reboot
        is the gentler of the two, because every boot lands in ``GROUND``. What
        makes it land there rather than resume a ``FLIGHT`` is HOSTD noting the
        reboot in ``last-profile`` before carrying it out (``resume.py``,
        condition 6). Missions need nothing from here: systemd stops DHS on the
        way down, and DHS closes its mission as ``shutdown``.
        """
        if self._reboot_timer is not None:
            self.log.info("reboot already pending; ignoring a second request")
            self._answer(command, RESULT_REFUSED, "a reboot is already pending")
            return
        self.log.warning(
            "reboot requested (request_id=%s); asking HOSTD in %.0fs",
            command.request_id,
            REBOOT_DELAY_SEC,
        )
        timer = threading.Timer(REBOOT_DELAY_SEC, self._relay_reboot, args=(command.request_id,))
        timer.daemon = True
        self._reboot_timer = timer
        timer.start()
        self._answer(
            command, RESULT_ACCEPTED, f"rebooting in {REBOOT_DELAY_SEC:.0f} s; back in GROUND"
        )

    def _relay_reboot(self, request_id: str | None) -> None:
        self.log.warning("relaying reboot to HOSTD")
        self.publish(
            "host_command",
            qos=1,
            action="reboot",
            request_id=request_id,
            params={"reason": "ground command"},
        )

    def _on_eps_status(self, data: dict[str, Any]) -> None:
        # Kept for the resume rule: the retained eps_status usually reaches OBC
        # before host_status does, when no candidate exists yet to weigh it
        # against — and waiting for the *next* one could take a whole STANDBY
        # cadence, as long as the evidence timeout itself.
        self._last_eps = data
        self._resume_on_evidence(data)
        reading = power_policy.reading_from(data)
        if reading is None:
            self.log.warning("eps_status carries no pack voltage; no power verdict")
            return
        target = power_policy.evaluate(reading, self.mission.state)
        if target is None:
            return
        # Volts first, because volts are what was compared. The percentage is
        # there for whoever is reading the log with the dashboard next to them,
        # and it is None on an EPS old enough not to publish one.
        self.log.info(
            "pack %.3f V (%s) (external_power=%s) calls for %s",
            reading.voltage,
            "?%" if reading.battery_percent is None else f"{reading.battery_percent:.1f}%",
            reading.external_power,
            target.value,
        )
        if target is MissionState.CRITICAL:
            self._enter_critical()
        elif target is MissionState.SAFE:
            # A power SAFE is not latched: it is cured by the very thing the
            # policy is watching, so it recovers on its own once the pack does.
            self._enter_safe("battery below the safe threshold", latch=False)
        elif target is MissionState.LOW_POWER:
            self.mission.fire(mission_machine.ENTER_LOW_POWER)
        else:
            self._recover(automatic=True)

    def _on_host_status(self, data: dict[str, Any]) -> None:
        self._weigh_resume(data)
        update = self.profile_machine.observe(data)
        if update is not None:
            self._apply_profile_update(update)

    def _note_report(self, topic: str) -> None:
        """Count a subsystem's own status message towards the bring-up."""
        service = REPORTER_FOR_TOPIC.get(topic)
        if service is not None and self._deploy is not None:
            self._deploy.note_report(service)

    def _on_heartbeat(self, data: dict[str, Any]) -> None:
        # Liveness only. A heartbeat says the process is running, which is not
        # what DEPLOY needs to know — see deploy.py.
        self.health.note(data)

    def _on_dhs_status(self, data: dict[str, Any]) -> None:
        recording = data.get("recording")
        if isinstance(recording, bool):
            self._dhs_recording = recording
            if not recording:
                self._flushed.set()

    def _on_adcs_status(self, data: dict[str, Any]) -> None:
        # ADCS owns the receiver; OBC only reads what ADCS reports about it and
        # never touches the device. A missing fix never fails the bring-up,
        # because indoors there will never be one.
        gnss = data.get("gnss")
        if self._deploy is not None and isinstance(gnss, dict):
            self._deploy.note_gnss(bool(gnss.get("fix")))

    # ── the profile ─────────────────────────────────────────────────────────

    def _request_apply(
        self,
        profile: Profile,
        request_id: str | None,
        ttl_minutes: float | None,
        mission_label: str | None,
        resume: bool,
    ) -> None:
        """Ask HOSTD for a profile. The whole of OBC's authority over the host.

        ``mission_label`` and ``resume`` are here for one reason each, and
        neither is HOSTD acquiring an opinion: the label is written into
        ``last-profile`` so a trip interrupted by a reset can be resumed under
        the name it was given, and ``resume`` is what makes HOSTD count this
        start against the boot-loop fence rather than clearing it.
        """
        self.publish(
            "host_command",
            qos=1,
            action="apply_profile",
            profile=profile.value,
            request_id=request_id,
            ttl_minutes=ttl_minutes,
            mission_label=mission_label,
            resume=resume,
        )

    # ── resuming an interrupted trip ────────────────────────────────────────

    def _weigh_resume(self, data: dict[str, Any]) -> None:
        """Decide, from HOSTD's report of the boot, whether a trip may resume.

        Everything except the mains reading can be settled here: whether this is
        a boot at all, what the previous run was, whether its TTL is still
        running and whether the boot-loop fence is out of budget. The reading
        itself is a measurement and has to be waited for — see
        ``_resume_on_evidence``.

        Runs at most once per boot: the first ``host_status`` that says ``boot``
        answers the question, and any answer — including a refusal — closes it,
        on HOSTD's side as well (``boot_settled``). Only an OBC restarted before
        it reached a verdict re-asks it. One restarted after would otherwise
        have weighed a mains reading taken hours later — a satellite unplugged
        at a desk, then `systemctl restart cubesat@obc` — and resumed a trip
        that had been over since the morning (found in review, 2026-12-04).
        """
        if self._boot_report is not None or self._resume is not None:
            return
        if not data.get("boot"):
            return
        verdict = resume_rule.candidate_from(
            data.get("previous"),
            now=self._wall_clock(),
            max_consecutive=config.RESUME_MAX_CONSECUTIVE,
        )
        if verdict.candidate is None:
            # Nothing to resume, and the reason is worth publishing even when it
            # is the dull one: this is the message that says a boot happened.
            self._report_boot(verdict)
            return
        self._resume = verdict.candidate
        self._resume_since = self._clock()
        self.log.info(
            "%s was interrupted; waiting for EPS to say whether there is mains",
            verdict.candidate.profile.value,
        )
        if self._last_eps is not None and self._fresh(self._last_eps):
            self._resume_on_evidence(self._last_eps)

    def _fresh(self, data: dict[str, Any]) -> bool:
        """Whether an ``eps_status`` was measured in this boot rather than before it.

        mosquitto may persist retained messages across its own restart, so the
        one already held can describe the moment before the reset — a pack
        unplugged at the start of a trip, say — and a resume taken on that
        would be a resume taken on the past. Its own timestamp decides, against
        the RTC-backed wall clock.
        """
        stamp = data.get("timestamp")
        if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
            return False
        return 0.0 <= self._wall_clock() - stamp <= EPS_EVIDENCE_MAX_AGE_SEC

    def _resume_on_evidence(self, data: dict[str, Any]) -> None:
        """The mains reading arrives: resume, or say why not.

        Only ``external_power`` is read, and only when it is an actual boolean.
        EPS publishes it from the X728 PLD pin; a payload that carries no such
        field, or carries something else, is not evidence and the wait
        continues until it times out.
        """
        candidate = self._resume
        if candidate is None:
            return
        external = data.get("external_power")
        if not isinstance(external, bool):
            return
        if external:
            self.log.info("mains is present, so this is a desk and not a trip; staying put")
            self._resume = None
            self._resume_since = None
            self._report_boot(
                resume_rule.Verdict(
                    resumed=False,
                    reason=resume_rule.MAINS,
                    previous=candidate.profile.value,
                )
            )
            return
        self._take_resume(candidate)

    def _expire_resume_wait(self) -> None:
        """Give up waiting for a mains reading that is not coming.

        The withholding rule, on the clock: no measurement is not a measurement
        of no mains. An EPS that never published is also a satellite that cannot
        see its own battery, which is a reason to stay somewhere reachable
        rather than to walk off into a profile with no Wi-Fi.
        """
        if self._resume is None or self._resume_since is None:
            return
        if self._clock() - self._resume_since < config.RESUME_EVIDENCE_TIMEOUT_SEC:
            return
        self.log.warning(
            "no eps_status in %.0f s; not resuming %s without knowing about mains",
            config.RESUME_EVIDENCE_TIMEOUT_SEC,
            self._resume.profile.value,
        )
        previous = self._resume.profile.value
        self._resume = None
        self._resume_since = None
        self._report_boot(
            resume_rule.Verdict(
                resumed=False, reason=resume_rule.NO_EVIDENCE, previous=previous
            )
        )

    def _take_resume(self, candidate: resume_rule.Candidate) -> None:
        """Ask for the interrupted profile back, on the terms it had before."""
        self._resume = None
        self._resume_since = None
        self.log.warning(
            "no mains at boot: resuming %s (label=%r, %s, resumes in a row: %d)",
            candidate.profile.value,
            candidate.mission_label,
            f"{candidate.ttl_minutes:.0f} min left" if candidate.ttl_minutes else "no ttl",
            candidate.resume_count,
        )
        requested = self.profile_machine.request(
            candidate.profile,
            ttl_minutes=candidate.ttl_minutes,
            mission_label=candidate.mission_label,
            resume=True,
        )
        if not requested:
            self._report_boot(
                resume_rule.Verdict(
                    resumed=False,
                    reason=resume_rule.NOT_RESUMABLE,
                    previous=candidate.profile.value,
                )
            )
            return
        # Armed on the request rather than on the achieved profile: what the
        # fence counts is short *lives*, and this process has been alive since
        # the boot whether or not HOSTD answers.
        self._settle_at = self._clock() + config.RESUME_SETTLE_SEC
        self._report_boot(
            resume_rule.Verdict(
                resumed=True, candidate=candidate, previous=candidate.profile.value
            )
        )

    def _settle_resume(self) -> None:
        """Tell HOSTD this session outlived the reset that started it.

        The boot-loop fence is a lifetime, not a counter: three resumes only
        mean a loop when all three were short. Sent once, and the record of
        having to send it is cleared first, so a HOSTD that never answers
        produces one message rather than one per tick.
        """
        if self._settle_at is None or self._clock() < self._settle_at:
            return
        self._settle_at = None
        self.log.info("resumed session has settled; clearing the resume count")
        self.publish("host_command", qos=1, action="clear_resume")

    def _report_boot(self, verdict: resume_rule.Verdict) -> None:
        """Record how this run began, for obc_status and thence for the radio.

        Published even when nothing was resumed and even when there was nothing
        to resume. A refusal that says nothing is indistinguishable from a
        satellite that never woke up, and this is the only message that can tell
        the difference.
        """
        self._boot_report = {
            "at": self._wall_clock(),
            "previous": verdict.previous,
            "resumed": verdict.resumed,
            "reason": verdict.reason,
        }
        self._publish_status()
        if not verdict.resumed:
            # The question is answered for this boot: tell HOSTD, so the boot
            # stops being one (an OBC restarted later must not re-ask it on
            # hours-old evidence) and so last-profile can finally record the
            # run in progress. A resume needs no message — the apply it asks
            # for is a non-boot apply, which settles both by itself.
            self.publish("host_command", qos=1, action="boot_settled")

    def _apply_profile_update(self, update: ProfileUpdate) -> None:
        # Every service derives its poll interval from this, so it has to follow
        # the profile even though OBC's own cadence is state-independent.
        self.cadence_scale = update.spec.power.cadence_scale
        if not update.changed:
            self._publish_status()
            return

        self.health.watch(update.spec.services)
        self._deploy = None
        self._fault_latched = False
        # apply_profile carries the new profile's governor, so there is nothing
        # to restore afterwards — only the record of having lowered it to clear.
        self._governor_lowered = False
        # Every profile change starts from STANDBY, including a change from one
        # active profile to another: DHS closes its mission on the way out, and
        # the new profile's hardware has not been self-tested yet.
        self.mission.fire(mission_machine.STAND_DOWN)
        self._publish_status()

        if update.active and update.matches_request:
            self._begin_deploy(update)
        elif update.active:
            self.log.error(
                "not deploying into %s: it is not the profile OBC asked for",
                update.achieved.value,
            )

    def _begin_deploy(self, update: ProfileUpdate) -> None:
        check = deploy.DeploySelfTest(update.spec, bus=self._bus, clock=self._clock)
        if not self.mission.fire(mission_machine.BEGIN_DEPLOY):
            return
        self._deploy = check
        check.begin()
        self._reconcile()

    # ── periodic reconciliation ─────────────────────────────────────────────

    def _reconcile(self) -> None:
        self._check_deploy()
        self._check_health()

    def _check_deploy(self) -> None:
        check = self._deploy
        if check is None or self.mission.state is not MissionState.DEPLOY:
            return
        outcome = check.evaluate()
        if outcome is deploy.Outcome.PENDING:
            return
        check.log_gnss()
        self._deploy = None
        if outcome is deploy.Outcome.PASSED:
            self.mission.fire(mission_machine.DEPLOY_COMPLETE)
            return
        for reason in check.failures:
            self.log.error("DEPLOY failed: %s", reason)
        self._enter_safe("deploy self-test failed", latch=True)

    def _check_health(self) -> None:
        if self.mission.state in (MissionState.BOOT, MissionState.SAFE, MissionState.CRITICAL):
            return
        if self.profile_machine.settling:
            # HOSTD is stopping and starting units on OBC's own request right
            # now: a goodbye arriving mid-switch is the switch, not a fault.
            # The first hardware run latched SAFE on exactly this — ADCS's last
            # will beat host_status by four seconds (2026-08-28).
            return
        lost = self.health.lost()
        if lost:
            self._enter_safe(f"subsystem(s) lost: {', '.join(lost)}", latch=True)

    # ── descent and recovery ────────────────────────────────────────────────

    def _enter_safe(self, reason: str, *, latch: bool) -> bool:
        entered = self.mission.fire(mission_machine.ENTER_SAFE)
        if entered:
            self.log.warning("entering SAFE: %s", reason)
        # Latch even if the transition was refused (we may already be in SAFE
        # for a milder reason): the fault is real either way, and forgetting it
        # is how a charging battery quietly clears a lost subsystem.
        self._fault_latched = self._fault_latched or latch
        return entered

    def _recover(self, *, automatic: bool = False) -> bool:
        """Climb back out of a descent. Returns whether the state moved."""
        if automatic and self._fault_latched:
            # The battery is fine, but what put us here was not the battery. A
            # ground `recover` is the only thing that clears that.
            self.log.info("power recovery withheld: SAFE is latched by a fault")
            return False
        self._fault_latched = False
        spec = self.profile_machine.spec
        if spec is not None and spec.mission is not MissionMode.ACTIVE:
            # Recovered inside a profile that asks for no mission is idle, not
            # flying: a MAINTENANCE satellite brought out of SAFE must land in
            # STANDBY — NOMINAL there would claim subsystems the profile has
            # stopped (bench-found 2026-08-28 in the old idle HOSTED profile,
            # the first `recover` ever sent to the hardware).
            return self.mission.fire(mission_machine.STAND_DOWN)
        return self.mission.fire(mission_machine.RECOVER)

    def _enter_critical(self) -> None:
        if not self.mission.fire(mission_machine.ENTER_CRITICAL):
            return
        self._flushed.clear()
        # In its own thread: the poweroff must not wait for OBC's 30 s tick, and
        # the grace must not block the message thread that is going to deliver
        # the very dhs_status it is waiting for.
        self._flush_thread = threading.Thread(
            target=self._flush_then_poweroff, name="critical-flush", daemon=True
        )
        self._flush_thread.start()

    def _flush_then_poweroff(self) -> None:
        if self._awaiting_flush():
            if self._flushed.wait(CRITICAL_FLUSH_GRACE_SEC):
                self.log.info("DHS closed its mission; powering off")
            else:
                self.log.warning(
                    "DHS did not report recording:false within %.0fs; powering off anyway",
                    CRITICAL_FLUSH_GRACE_SEC,
                )
        # No new command for this: DHS closes its mission on seeing CRITICAL in
        # the retained obc_status. State-driven is the point of that topic.
        self.publish(
            "host_command",
            qos=1,
            action="poweroff",
            params={"reason": EndReason.BATTERY_CRITICAL.value},
        )

    def _awaiting_flush(self) -> bool:
        spec = self.profile_machine.spec
        if spec is None or "dhs" not in spec.services:
            # A profile that never started a recorder has nothing to flush.
            return False
        return self._dhs_recording is not False

    # ── outbound status ─────────────────────────────────────────────────────

    def _on_state_change(self, _previous: MissionState, current: MissionState) -> None:
        self._publish_status()
        self._reconcile_governor(current)

    def _reconcile_governor(self, current: MissionState) -> None:
        """Ask HOSTD for the CPU governor this state wants.

        Tracked as a flag rather than keyed on the previous state, because the
        way out of LOW_POWER is not always direct: a battery that keeps falling
        goes LOW_POWER -> SAFE, and the recovery from there lands in NOMINAL
        having never passed back through LOW_POWER.
        """
        if current is MissionState.LOW_POWER and not self._governor_lowered:
            self._governor_lowered = True
            self._request_governor(LOW_POWER_GOVERNOR)
        elif current is MissionState.NOMINAL and self._governor_lowered:
            self._governor_lowered = False
            spec = self.profile_machine.spec
            if spec is not None:
                self._request_governor(spec.power.governor)

    def _request_governor(self, governor: str) -> None:
        self.publish(
            "host_command", qos=1, action="set_governor", params={"governor": governor}
        )

    def _publish_status(self) -> None:
        """Publish the retained status: one message, everything a subsystem needs.

        ``persistence`` and ``mission_label`` are here so DHS can open a mission
        from this alone, and ``cadence_scale`` so every service can derive its own
        poll interval — no second channel, no request/response at startup.

        Before HOSTD's retained ``host_status`` has been seen, the profile is
        genuinely unknown and is published as null with persistence ``none``.
        Naming the default profile here instead would be a guess, and a guess
        that happens to permit writing telemetry rows against the wrong profile.

        ``subsystems`` is OBC's own health verdict, published so the ground can
        tell "off because the profile never started it" from "expected and
        silent" — without it a dashboard has to guess, and both guesses are
        wrong somewhere: FAIL on a service MAINTENANCE never launched, or a grey
        shrug on a service that died. ``lost`` is empty while a profile switch
        is settling, for the same reason _check_health suppresses the verdict
        then: a goodbye arriving mid-switch is the switch, not a fault.
        """
        spec = self.profile_machine.spec
        self.publish(
            "obc_status",
            qos=1,
            status=self.mission.state.value,
            profile=spec.name.value if spec else None,
            cadence_scale=spec.power.cadence_scale if spec else 1.0,
            persistence=(spec.persistence if spec else Persistence.NONE).value,
            mission_label=self.profile_machine.label,
            # Why this profile is active. DHS records it in the mission row, so
            # a trip that a reset split in two is legible as one afterwards.
            mission_start_reason=self.profile_machine.start_reason,
            # How this run began: what was interrupted, whether it was resumed,
            # and when not, why. Null until the first host_status has been
            # weighed — the honest answer before HOSTD has said anything.
            boot=self._boot_report,
            subsystems={
                "watched": sorted(self.health.watched),
                "lost": [] if self.profile_machine.settling else list(self.health.lost()),
            },
        )
