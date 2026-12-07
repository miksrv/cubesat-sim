"""HOSTD: the hands, with no opinions.

Every test here runs unprivileged and starts no process — the executor is the
recording one, so what is asserted is the exact sequence of commands HOSTD would
have run, which is the only thing this service is.
"""

from __future__ import annotations

import pytest

from cubesat.common import config, profiles
from cubesat.common import last_profile as last_profile_file
from cubesat.common.states import Profile
from cubesat.common.topics import TOPICS
from cubesat.hostd.allowlist import DASHBOARD_UNIT, MDNS_UNIT, Refused, unit_for
from cubesat.hostd.executor import ExecutorError
from cubesat.hostd.service import HostdService
from tests.unit.hostd.test_executor import ScriptedExecutor
from tests.unit.hostd.test_network import AP_CONNECTION, SSID_QUERY

MISSION_UNITS = tuple(unit_for(service) for service in ("adcs", "comms", "dhs", "payload"))

#: Fixed wall clock, so a ten-hour TTL is an arithmetic assertion.
NOW = 1_700_000_000.0

#: This file's own profile document, not the shipped config/profiles.yaml: a
#: test must not read a production config value (CLAUDE.md), and every number
#: below is one a test asserts on.
PROFILES = """
default_profile: GROUND
profiles:
  GROUND:
    mission: active
    network:
      mode: client
      fallback: cubesat-ap
      fallback_attempts: 1
      advertise_mdns: true
    services: [adcs, payload, dhs, comms]
    dashboard: true
    persistence: none
    downlink: { lora: true, beacon: false }
    power: { governor: ondemand }
    ttl_minutes: null
  FLIGHT:
    mission: active
    network: { mode: "off" }
    services: [adcs, payload, dhs, comms]
    dashboard: false
    persistence: mission_db
    downlink: { lora: true }
    power: { governor: powersave }
    ttl_minutes: 600
  MAINTENANCE:
    mission: none
    network:
      mode: client
      fallback: cubesat-ap
      fallback_attempts: 1
      advertise_mdns: true
    services: []
    dashboard: false
    persistence: none
    downlink: { lora: false }
    ttl_minutes: 240
"""

#: What makes GROUND fall back to its access point: the interface never says
#: it joined anything.
NO_NETWORK = ("nmcli", "-g", "GENERAL.STATE", "device", "show")


@pytest.fixture(autouse=True)
def last_profile(tmp_path, monkeypatch):
    """Keep HOSTD's two files out of the shared test directories.

    OBC's own tests assert that nothing but HOSTD ever creates them, and a
    stray ``current-profile`` would make the next HOSTD built here believe it
    is restarting within a boot.
    """
    path = tmp_path / "last-profile"
    monkeypatch.setattr(config, "LAST_PROFILE_FILE", path)
    monkeypatch.setattr(config, "CURRENT_PROFILE_FILE", tmp_path / "current-profile")
    return path


@pytest.fixture
def profile_document(tmp_path):
    path = tmp_path / "profiles.yaml"
    path.write_text(PROFILES)
    return profiles.load(path)


@pytest.fixture
def build(service_factory, profile_document):
    """Build HOSTD over a recording executor, optionally with units already up."""

    def make(states=None, profile_config=None, **kwargs):
        executor = ScriptedExecutor(states=states)
        service, client = service_factory(
            HostdService,
            profiles=profile_config or profile_document,
            executor=executor,
            socket_path=None,
            **{"clock": lambda: NOW, **kwargs},
        )
        return service, client, executor

    return make


@pytest.fixture
def hostd(build):
    """A freshly booted host: nothing of ours is running yet."""
    return build()


def units_touched(executor, verb):
    """Which profile units were started or stopped.

    The mDNS daemon is filtered out: it is the network module's own lever, and
    it is asserted there.
    """
    return [
        call[2]
        for call in executor.calls
        if call[:2] == ("systemctl", verb) and call[2] != MDNS_UNIT
    ]


def test_hostd_never_learns_what_the_mission_is_doing(hostd):
    # The moment it subscribes to obc/status, the privilege split has a hole in
    # it: HOSTD would have a reason to decide something.
    service, client, _ = hostd
    client.connect_ok()
    assert client.subscribed == [TOPICS["host_command"]]
    assert service.mission_state is None


def test_hostd_has_no_periodic_work_of_its_own(hostd):
    service, client, _ = hostd
    service.tick()
    assert client.published == []


# ── startup ─────────────────────────────────────────────────────────────────


def test_the_boot_applies_the_default_profile_and_never_the_previous_one(hostd, caplog):
    # The decisive case from docs/concept.md: a satellite that hit CRITICAL on a
    # trip in FLIGHT and is plugged in at a desk hours later must not come back
    # up with Wi-Fi off and no SSH.
    service, client, executor = hostd
    config.LAST_PROFILE_FILE.write_text("FLIGHT\n")

    with caplog.at_level("INFO"):
        service.on_start()

    assert "previous run left profile FLIGHT" in caplog.text
    assert "not restoring it" in caplog.text
    # The pre-2026-09-03 spelling — a bare profile name — was still read, and
    # the file is left alone until OBC has weighed it (boot_settled): a second
    # reset before then must still find the interrupted run. The tmpfs copy
    # describes this run at once.
    assert config.LAST_PROFILE_FILE.read_text() == "FLIGHT\n"
    assert last_profile_file.read(config.CURRENT_PROFILE_FILE).profile == Profile.GROUND.value
    # What the interrupted run was doing is published rather than acted on: OBC
    # weighs it against a mains reading, and HOSTD keeps no opinion (W11).
    assert client.last(TOPICS["host_status"])["previous"]["profile"] == "FLIGHT"
    assert client.last(TOPICS["host_status"])["boot"] is True
    status = client.last(TOPICS["host_status"])
    assert status["profile"] == status["profile_requested"] == Profile.GROUND.value
    # GROUND runs everything a person looking at the satellite needs.
    assert sorted(units_touched(executor, "start")) == [DASHBOARD_UNIT, *MISSION_UNITS]
    # Nothing was running, so nothing was stopped: the state of every unit is
    # read before a stop is issued, not after.
    assert units_touched(executor, "stop") == []


def test_an_unrecorded_previous_profile_is_not_an_error(hostd, caplog):
    service, _, _ = hostd
    config.LAST_PROFILE_FILE.unlink(missing_ok=True)
    with caplog.at_level("INFO"):
        service.on_start()
    assert "(unrecorded)" in caplog.text


def test_the_status_is_retained_at_qos_1_so_a_late_subscriber_learns_the_truth(hostd):
    service, client, _ = hostd
    service.on_start()
    published = client.published[-1]
    assert published.topic == TOPICS["host_status"]
    assert published.retain is True
    assert published.qos == 1


# ── apply_profile ───────────────────────────────────────────────────────────


def test_ground_with_no_network_falls_back_to_its_access_point(build):
    # The satellite switched on somewhere new: none of the saved networks
    # answers, so it becomes the network and the address on its sticker works.
    service, client, executor = build()
    executor.fails = (NO_NETWORK,)
    # What NetworkManager answers when asked what the connection broadcasts. The
    # SSID is not in profiles.yaml at all since 2026-09-04 — the profile names a
    # connection, and the name a visitor types comes from the radio's own answer.
    executor.outputs[SSID_QUERY] = "cubesat\n"
    service.handle({"action": "apply_profile", "profile": "GROUND", "request_id": "req_010"})

    assert sorted(units_touched(executor, "start")) == [DASHBOARD_UNIT, *MISSION_UNITS]
    assert ("nmcli", "connection", "up", AP_CONNECTION, "ifname", "wlan0") in executor.calls

    status = client.last(TOPICS["host_status"])
    assert status["profile"] == "GROUND"
    assert status["network"] == {
        "mode": "ap",
        "ssid": "cubesat",
        "clients": 0,
        "fallback": True,
        "address": None,
    }
    assert status["governor"] == "ondemand"
    assert status["errors"] == []
    assert status["units"][unit_for("adcs")] == "active"


def test_ground_on_a_known_network_stays_a_client(hostd):
    service, client, executor = hostd
    service.handle({"action": "apply_profile", "profile": "GROUND"})
    assert client.last(TOPICS["host_status"])["network"]["mode"] == "client"
    assert not any(call[:3] == ("nmcli", "connection", "up") for call in executor.calls)


def test_the_order_is_stop_then_network_then_start(build):
    # The units being stopped hold the I2C bus, the camera and the radio the
    # incoming ones are about to want; and the services come up onto a network
    # that is already in the mode they were promised.
    service, _, executor = build(dict.fromkeys(MISSION_UNITS, "active"))
    executor.fails = (NO_NETWORK,)
    service.handle({"action": "apply_profile", "profile": "MAINTENANCE"})
    service.handle({"action": "apply_profile", "profile": "GROUND"})
    # MAINTENANCE stopped the mission units; GROUND has the same network, so
    # take the radio through FLIGHT to see all three steps in one apply.
    service.handle({"action": "apply_profile", "profile": "FLIGHT"})
    executor.calls.clear()
    service.handle({"action": "apply_profile", "profile": "MAINTENANCE"})

    verbs = [call for call in executor.calls if call[:1] == ("systemctl",) or call[0] == "nmcli"]
    stopped = max(i for i, call in enumerate(verbs) if call[:2] == ("systemctl", "stop"))
    radio = next(i for i, call in enumerate(verbs) if call[:3] == ("nmcli", "radio", "wifi"))
    assert stopped < radio
    executor.calls.clear()
    service.handle({"action": "apply_profile", "profile": "FLIGHT"})
    service.handle({"action": "apply_profile", "profile": "GROUND"})
    verbs = [call for call in executor.calls if call[:1] == ("systemctl",) or call[0] == "nmcli"]
    ap = max(i for i, call in enumerate(verbs) if call[:3] == ("nmcli", "connection", "up"))
    started = max(i for i, call in enumerate(verbs) if call[:2] == ("systemctl", "start"))
    assert ap < started


def test_applying_the_active_profile_again_restarts_nothing(hostd):
    # A profile switch during a demonstration must not bounce the service
    # driving the screen.
    service, client, executor = hostd
    service.handle({"action": "apply_profile", "profile": "GROUND"})
    executor.calls.clear()

    service.handle({"action": "apply_profile", "profile": "GROUND"})

    assert units_touched(executor, "start") == []
    assert units_touched(executor, "stop") == []
    # And the access point was not dropped and rebuilt underneath its clients.
    assert not any(call[:3] == ("nmcli", "connection", "up") for call in executor.calls)
    assert client.last(TOPICS["host_status"])["profile"] == "GROUND"


def test_switching_profiles_stops_what_the_new_one_does_not_ask_for(hostd):
    service, _, executor = hostd
    service.handle({"action": "apply_profile", "profile": "GROUND"})
    executor.calls.clear()

    # FLIGHT runs the same four services but no dashboard: exactly one unit
    # stops, and nothing already running is restarted.
    service.handle({"action": "apply_profile", "profile": "FLIGHT"})

    assert units_touched(executor, "stop") == [DASHBOARD_UNIT]
    assert units_touched(executor, "start") == []


def test_an_unknown_profile_is_refused_and_nothing_is_touched(hostd):
    # A profile that does not exist is not a reason to leave the platform
    # half-way between two that do.
    service, client, executor = hostd
    service.handle({"action": "apply_profile", "profile": "GROUND"})
    executor.calls.clear()

    result = service.handle({"action": "apply_profile", "profile": "PARTY"})

    assert executor.calls == []
    assert result["ok"] is False
    status = client.last(TOPICS["host_status"])
    assert status["profile"] == "GROUND"
    assert status["profile_requested"] == "PARTY"
    assert "unknown profile" in status["errors"][0]


def test_apply_profile_without_a_profile_at_all_is_refused(hostd):
    service, client, executor = hostd
    assert service.handle({"action": "apply_profile"})["ok"] is False
    assert executor.calls == []
    assert client.last(TOPICS["host_status"])["errors"]


def test_a_profile_can_also_be_named_the_way_a_ground_command_names_it(hostd):
    # Tolerance about shape, not a second vocabulary: the actions, the checks
    # and the effects are the same ones.
    service, client, _ = hostd
    service.handle({"action": "apply_profile", "params": {"profile": "GROUND"}})
    assert client.last(TOPICS["host_status"])["profile"] == "GROUND"


# ── partial application ─────────────────────────────────────────────────────


def test_a_unit_that_refuses_to_start_does_not_let_the_profile_claim_success(hostd):
    # OBC refuses to deploy into a profile it did not get; a `profile` field
    # that claimed success would take that guard away.
    service, client, executor = hostd
    service.handle({"action": "apply_profile", "profile": "MAINTENANCE"})
    executor.fails = (("systemctl", "start", unit_for("dhs")),)

    result = service.handle({"action": "apply_profile", "profile": "GROUND"})

    assert result["ok"] is False
    status = client.last(TOPICS["host_status"])
    assert status["profile"] == "MAINTENANCE"
    assert status["profile_requested"] == "GROUND"
    assert any(unit_for("dhs") in error for error in status["errors"])
    # The rest of the profile was still applied: a platform that got its AP but
    # not its recorder is a state worth reaching and seeing.
    assert unit_for("adcs") in units_touched(executor, "start")


def test_the_mdns_daemon_is_not_swept_up_with_the_profiles_units(build):
    # It is permitted, so that the allowlist is the whole inventory of what root
    # can systemctl — but it is HOSTD's own lever, so "stop everything this
    # profile did not ask for" must leave it to the network module.
    service, client, executor = build({MDNS_UNIT: "active"})

    service.handle({"action": "apply_profile", "profile": "GROUND"})  # advertise_mdns: true

    assert ("systemctl", "stop", MDNS_UNIT) not in executor.calls
    assert ("systemctl", "start", MDNS_UNIT) in executor.calls
    # And it is not reported as one of the profile's units either.
    assert MDNS_UNIT not in client.last(TOPICS["host_status"])["units"]


def test_a_boot_profile_that_only_half_applied_still_says_what_it_wanted(hostd):
    # Nothing has ever fully applied, so `profile` is null — and this is then
    # the only message that says why the satellite is sitting in STANDBY. The
    # requested name and the errors have to be in it, or it is not worth logging.
    service, client, executor = hostd
    executor.fails = (("nmcli", "radio"),)

    service.on_start()

    status = client.last(TOPICS["host_status"])
    assert status["profile"] is None
    assert status["profile_requested"] == Profile.GROUND.value
    assert status["errors"] and all(isinstance(error, str) for error in status["errors"])
    assert any("radio" in error for error in status["errors"])
    # And the rest of the report is still a report: units were read, the mode is
    # not claimed to be the one that failed.
    assert status["units"]
    assert status["network"]["mode"] == "unknown"


def test_an_access_point_that_never_came_up_is_a_partial_application(hostd):
    # The real failure this distinction exists for: services running, no network.
    service, client, executor = hostd
    executor.fails = (NO_NETWORK, ("nmcli", "connection", "up"))

    service.handle({"action": "apply_profile", "profile": "GROUND"})

    status = client.last(TOPICS["host_status"])
    assert status["profile"] is None
    assert status["profile_requested"] == "GROUND"
    assert status["network"]["mode"] == "unknown"
    assert any(AP_CONNECTION in error for error in status["errors"])
    assert unit_for("adcs") in units_touched(executor, "start")


def test_a_network_that_failed_is_retried_on_the_next_application(hostd):
    # Otherwise the "already in this mode" shortcut would make a failed AP
    # permanent until a different profile happened to be applied.
    service, _, executor = hostd
    executor.fails = (NO_NETWORK, ("nmcli", "connection", "up"))
    service.handle({"action": "apply_profile", "profile": "GROUND"})
    executor.fails = (NO_NETWORK,)
    executor.calls.clear()

    service.handle({"action": "apply_profile", "profile": "GROUND"})

    assert any(call[:3] == ("nmcli", "connection", "up") for call in executor.calls)


def test_a_unit_outside_the_allowlist_is_reported_and_never_spawned(hostd, monkeypatch):
    # Defence in depth: the units come from the allowlist itself, so this can
    # only happen if a future change lets one through. It must be reported, and
    # the rest of the profile must still be applied.
    service, client, _ = hostd

    def refuse(unit):
        raise Refused(f"{unit} is not on the allowlist")

    monkeypatch.setattr(service._host, "unit_state", refuse)
    service.handle({"action": "apply_profile", "profile": "GROUND"})

    status = client.last(TOPICS["host_status"])
    assert status["profile"] is None
    assert any("not on the allowlist" in error for error in status["errors"])


def test_a_governor_that_cannot_be_set_is_a_partial_application(hostd):
    service, client, executor = hostd
    executor.governor_error = "sysfs is read-only"
    service.handle({"action": "apply_profile", "profile": "GROUND"})
    status = client.last(TOPICS["host_status"])
    assert status["profile"] is None
    assert status["governor"] is None
    assert any("governor" in error for error in status["errors"])


def test_failing_to_note_the_profile_is_reported_but_does_not_fail_it(hostd, monkeypatch, tmp_path):
    # last-profile is information, never instruction: losing it does not make
    # the platform any less the profile it now is.
    service, client, _ = hostd
    monkeypatch.setattr(config, "LAST_PROFILE_FILE", tmp_path)  # a directory

    service.handle({"action": "apply_profile", "profile": "GROUND"})

    status = client.last(TOPICS["host_status"])
    assert status["profile"] == "GROUND"
    assert any("could not record the profile" in error for error in status["errors"])


# ── the TTL ─────────────────────────────────────────────────────────────────


def test_the_expiry_of_a_flight_profile_is_published_as_an_absolute_moment(hostd):
    # HOSTD holds the applied profile, so an OBC restart recovers the deadline
    # from this retained message instead of forgetting it.
    service, client, _ = hostd
    service.handle({"action": "apply_profile", "profile": "FLIGHT"})
    assert client.last(TOPICS["host_status"])["ttl_expires_at"] == NOW + 600 * 60


def test_a_ttl_on_the_command_wins_over_the_profiles_own(hostd):
    service, client, _ = hostd
    service.handle({"action": "apply_profile", "profile": "FLIGHT", "ttl_minutes": 30})
    assert client.last(TOPICS["host_status"])["ttl_expires_at"] == NOW + 30 * 60


@pytest.mark.parametrize("ttl", [None, 0, -5, True, "soon", float("inf"), float("nan")])
def test_a_meaningless_ttl_falls_back_to_the_profiles_own(hostd, ttl):
    # inf and nan included: either would publish a deadline that is not a
    # number JSON can carry, and inf would mean a FLIGHT that never expires.
    service, client, _ = hostd
    service.handle({"action": "apply_profile", "profile": "FLIGHT", "ttl_minutes": ttl})
    assert client.last(TOPICS["host_status"])["ttl_expires_at"] == NOW + 600 * 60


def test_a_profile_with_no_expiry_publishes_null(hostd):
    service, client, _ = hostd
    service.handle({"action": "apply_profile", "profile": "GROUND"})
    assert client.last(TOPICS["host_status"])["ttl_expires_at"] is None


def test_hostd_does_not_act_on_an_expiry_it_has_published(service_factory):
    # What an expiry *means* is a decision, and decisions live in OBC.
    clock = {"now": NOW}
    service, client = service_factory(
        HostdService,
        profiles=profiles.load(),
        executor=ScriptedExecutor(),
        socket_path=None,
        clock=lambda: clock["now"],
    )
    service.handle({"action": "apply_profile", "profile": "FLIGHT"})
    published = len(client.published)

    clock["now"] += 600 * 60 + 1
    service.tick()

    assert len(client.published) == published
    assert client.last(TOPICS["host_status"])["profile"] == "FLIGHT"


# ── the record of the previous run, and the resume count ────────────────────


def read_file():
    return last_profile_file.read(config.LAST_PROFILE_FILE)


def test_the_file_records_what_a_resume_would_need_to_know(hostd):
    # Everything the rule in obc/resume.py weighs, written by the one process
    # that knows it: the profile, its absolute deadline and the mission's name.
    service, _, _ = hostd
    service.handle(
        {"action": "apply_profile", "profile": "FLIGHT", "mission_label": "walk to work"}
    )
    written = read_file()
    assert written.profile == "FLIGHT"
    assert written.ttl_expires_at == NOW + 600 * 60
    assert written.mission_label == "walk to work"
    assert written.written_at == NOW


@pytest.mark.parametrize("label", [None, "", 7, {"$ne": None}])
def test_a_label_that_is_not_a_name_is_not_written(hostd, label):
    # This arrives from a ground command that may have come over the radio.
    service, _, _ = hostd
    service.handle({"action": "apply_profile", "profile": "FLIGHT", "mission_label": label})
    assert read_file().mission_label is None


def test_a_resume_counts_and_the_boot_that_follows_it_carries_the_count(hostd, build):
    # The fence's whole mechanism on this side: a reset that lands back here
    # must not forget how many resets preceded it, or three short lives in a row
    # would read as the first one every time.
    service, _, _ = hostd
    service.handle({"action": "apply_profile", "profile": "FLIGHT", "resume": True})
    assert read_file().resume_count == 1

    # A second satellite process over the same file — which is what a reboot is.
    again, client, _ = build()
    again.on_start()
    assert client.last(TOPICS["host_status"])["previous"]["resume_count"] == 1
    # The boot-time default carries it forward rather than clearing it.
    assert read_file().resume_count == 1
    again.handle({"action": "apply_profile", "profile": "FLIGHT", "resume": True})
    assert read_file().resume_count == 2


def test_a_profile_asked_for_by_anybody_clears_the_count(hostd):
    # A decision other than a resume has been taken, so this is not a loop: a
    # ground command, or a TTL sending the satellite back to GROUND.
    service, _, _ = hostd
    service.handle({"action": "apply_profile", "profile": "FLIGHT", "resume": True})
    service.handle({"action": "apply_profile", "profile": "GROUND"})
    assert read_file().resume_count == 0


def test_clear_resume_zeroes_the_count_without_touching_the_platform(hostd):
    service, client, executor = hostd
    service.handle({"action": "apply_profile", "profile": "FLIGHT", "resume": True})
    started = list(units_touched(executor, "start"))

    assert service.handle({"action": "clear_resume"})["ok"] is True

    assert read_file().resume_count == 0
    # Still FLIGHT, still the same units: this rewrites one integer.
    assert read_file().profile == "FLIGHT"
    assert client.last(TOPICS["host_status"])["profile"] == "FLIGHT"
    assert list(units_touched(executor, "start")) == started


def test_clear_resume_on_a_session_that_was_never_a_resume_is_a_no_op(hostd):
    # OBC may send it after a FLIGHT entered by hand and then restarted.
    service, _, _ = hostd
    service.handle({"action": "apply_profile", "profile": "FLIGHT"})
    assert service.handle({"action": "clear_resume"})["ok"] is True
    assert read_file().resume_count == 0


def test_clear_resume_survives_a_file_it_cannot_write(hostd, monkeypatch, tmp_path):
    service, _, _ = hostd
    service.handle({"action": "apply_profile", "profile": "FLIGHT", "resume": True})
    monkeypatch.setattr(config, "LAST_PROFILE_FILE", tmp_path)  # a directory
    result = service.handle({"action": "clear_resume"})
    assert result["ok"] is True
    assert any("could not clear the resume count" in error for error in result["errors"])


def test_the_boot_flag_says_whether_anybody_has_asked_for_a_profile_yet(hostd):
    # What lets OBC tell a boot from a `systemctl restart cubesat@obc`: a human
    # who has already asked for a profile has said what they want.
    service, client, _ = hostd
    service.on_start()
    assert client.last(TOPICS["host_status"])["boot"] is True

    service.handle({"action": "apply_profile", "profile": "GROUND"})
    assert client.last(TOPICS["host_status"])["boot"] is False


def test_a_resume_is_not_a_boot_either(hostd):
    service, client, _ = hostd
    service.on_start()
    service.handle({"action": "apply_profile", "profile": "FLIGHT", "resume": True})
    assert client.last(TOPICS["host_status"])["boot"] is False


def test_a_first_ever_start_publishes_no_previous_run(hostd):
    service, client, _ = hostd
    config.LAST_PROFILE_FILE.unlink(missing_ok=True)
    service.on_start()
    assert client.last(TOPICS["host_status"])["previous"] is None


# ── restart_service ─────────────────────────────────────────────────────────


def test_restarting_one_service_touches_only_that_unit(hostd):
    # Why the action exists at all: re-applying a profile to restart one service
    # would stop and start everything else the profile names, which in GROUND means
    # taking the dashboard away from a room full of people.
    service, client, executor = hostd
    service.handle({"action": "apply_profile", "profile": "GROUND"})
    executor.calls.clear()

    result = service.handle({"action": "restart_service", "params": {"service": "adcs"}})

    assert result["ok"] is True
    assert ("systemctl", "restart", "cubesat@adcs.service") in executor.calls
    restarted = [call for call in executor.calls if "restart" in call]
    assert len(restarted) == 1
    # And it is not a change of profile.
    assert client.last(TOPICS["host_status"])["profile"] == "GROUND"


def test_a_service_this_satellite_does_not_have_is_refused(hostd):
    # Checked against the profile model rather than a string pattern, so this
    # command can reach exactly what a profile can and nothing more.
    service, client, executor = hostd
    result = service.handle({"action": "restart_service", "params": {"service": "telegram"}})

    assert result["ok"] is False
    assert executor.calls == []
    assert "unknown service 'telegram'" in client.last(TOPICS["host_status"])["errors"][0]


def test_a_unit_name_instead_of_a_service_name_is_refused(hostd):
    # The vocabulary on the bus names subsystems; a ground client that could name
    # a unit would be reaching past it into systemd.
    service, client, executor = hostd
    result = service.handle(
        {"action": "restart_service", "params": {"service": "cubesat@adcs.service"}}
    )
    assert result["ok"] is False
    assert executor.calls == []


def test_restart_service_with_no_service_named_is_reported(hostd):
    service, client, executor = hostd
    assert service.handle({"action": "restart_service"})["ok"] is False
    assert executor.calls == []
    assert "without a service name" in client.last(TOPICS["host_status"])["errors"][0]


def test_a_restart_that_systemd_refuses_is_reported_not_raised(build, tmp_path):
    # A unit that will not come back is a fact for host_status, not a traceback
    # in the only privileged process on the satellite.
    service, client, _executor = build()
    service._executor.fails = (("systemctl", "restart"),)

    result = service.handle({"action": "restart_service", "params": {"service": "dhs"}})

    assert result["ok"] is False
    assert "restart cubesat@dhs.service" in client.last(TOPICS["host_status"])["errors"][0]


# ── set_governor ────────────────────────────────────────────────────────────


def test_set_governor_changes_the_governor_and_nothing_else(hostd):
    # LOW_POWER lowers the governor inside the profile it is already in.
    service, client, executor = hostd
    service.handle({"action": "apply_profile", "profile": "GROUND"})
    executor.calls.clear()

    result = service.handle({"action": "set_governor", "params": {"governor": "powersave"}})

    assert result["ok"] is True
    assert executor.governors[-1] == "powersave"
    assert executor.calls == []
    status = client.last(TOPICS["host_status"])
    assert status["governor"] == "powersave"
    assert status["profile"] == "GROUND"


def test_an_unknown_governor_is_refused_without_touching_the_host(hostd):
    service, client, executor = hostd
    service.handle({"action": "set_governor", "params": {"governor": "ludicrous"}})
    assert executor.governors == []
    assert "unknown CPU governor" in client.last(TOPICS["host_status"])["errors"][0]


def test_set_governor_with_no_governor_named_is_reported(hostd):
    service, client, executor = hostd
    assert service.handle({"action": "set_governor"})["ok"] is False
    assert executor.governors == []
    assert client.last(TOPICS["host_status"])["errors"]


# ── poweroff ────────────────────────────────────────────────────────────────


def test_poweroff_is_the_one_action_that_changes_host_power(hostd, caplog):
    service, client, executor = hostd
    with caplog.at_level("WARNING"):
        result = service.handle({"action": "poweroff", "params": {"reason": "battery_critical"}})
    assert result["ok"] is True
    assert executor.calls[-1] == ("systemctl", "poweroff")
    assert "battery_critical" in caplog.text
    # The status still goes out: systemctl poweroff returns immediately, and a
    # retained message claiming a healthy platform that is off would be a lie.
    assert client.last(TOPICS["host_status"])["errors"] == []


def test_a_poweroff_with_no_reason_is_still_executed(hostd, caplog):
    service, _, executor = hostd
    with caplog.at_level("WARNING"):
        service.handle({"action": "poweroff"})
    assert executor.calls[-1] == ("systemctl", "poweroff")
    assert "unspecified" in caplog.text


def test_a_poweroff_that_fails_is_reported_so_obc_knows_the_host_is_still_up(hostd):
    service, client, executor = hostd
    executor.fails = (("systemctl", "poweroff"),)
    assert service.handle({"action": "poweroff"})["ok"] is False
    assert any("poweroff" in error for error in client.last(TOPICS["host_status"])["errors"])


# ── the vocabulary is fixed ─────────────────────────────────────────────────


def test_an_action_hostd_does_not_know_is_reported_and_not_guessed_at(hostd, caplog):
    service, client, executor = hostd
    with caplog.at_level("ERROR"):
        result = service.handle({"action": "reflash_the_radio"})
    assert result["ok"] is False
    assert executor.calls == []
    assert client.last(TOPICS["host_status"])["errors"] == ["unknown action 'reflash_the_radio'"]


def test_an_action_arriving_over_mqtt_takes_the_same_path(hostd):
    service, client, _ = hostd
    client.connect_ok()
    client.deliver(TOPICS["host_command"], {"action": "apply_profile", "profile": "MAINTENANCE"})
    assert client.last(TOPICS["host_status"])["profile"] == "MAINTENANCE"


def test_a_unit_that_refuses_to_stop_is_a_partial_application(build):
    service, client, executor = build(dict.fromkeys([DASHBOARD_UNIT], "active"))
    executor.fails = (("systemctl", "stop", DASHBOARD_UNIT),)

    result = service.handle({"action": "apply_profile", "profile": "FLIGHT"})

    assert result["ok"] is False
    assert any(f"stop {DASHBOARD_UNIT}" in error for error in result["errors"])
    # The rest still went ahead.
    assert sorted(units_touched(executor, "start")) == sorted(MISSION_UNITS)


def test_maintenance_stops_everything_ground_left_running(build):
    # Into the workshop: the dashboard, the sensors and the link all go, COMMS
    # included, because reflashing the Heltec needs /dev/serial0 free.
    active = dict.fromkeys([DASHBOARD_UNIT, *MISSION_UNITS], "active")
    service, _, executor = build(active)

    service.handle({"action": "apply_profile", "profile": "MAINTENANCE"})

    assert sorted(units_touched(executor, "stop")) == sorted([DASHBOARD_UNIT, *MISSION_UNITS])
    assert units_touched(executor, "start") == []


def test_the_real_executor_is_asked_for_when_none_is_given(service_factory, monkeypatch):
    # The wiring, not the executor: unprivileged and without the mock flag, the
    # service refuses to exist rather than reporting profiles it never applied.
    monkeypatch.delenv("CUBESAT_MOCK_HOST", raising=False)
    monkeypatch.setattr("os.geteuid", lambda: 1000)
    with pytest.raises(Exception, match="needs root"):
        service_factory(HostdService, profiles=profiles.load(), socket_path=None)


def test_a_host_action_that_explodes_unexpectedly_is_reported_not_raised(hostd, monkeypatch):
    service, client, _ = hostd

    def explode(_unit):
        raise ExecutorError("dbus is not answering")

    monkeypatch.setattr(service._host, "unit_state", explode)
    service.handle({"action": "apply_profile", "profile": "GROUND"})
    assert client.last(TOPICS["host_status"])["profile"] is None


def test_a_reconnect_before_the_first_profile_publishes_nothing(hostd):
    # The connect callback arrives ahead of on_start. An empty status is not
    # neutral: OBC reads a null profile as "HOSTD has not applied any profile"
    # and says so at ERROR, so publishing one on every boot would announce a
    # fault that resolves itself a moment later — which is how a real one stops
    # being noticed.
    service, client = hostd[0], hostd[1]
    service.on_connected()
    assert client.payloads(TOPICS["host_status"]) == []


def test_a_reconnect_republishes_the_retained_host_status(hostd):
    # OBC learns the active profile only from this retained message. A broker
    # restart discards it, and HOSTD publishes only when it has done something —
    # so without this, OBC would sit in STANDBY under a fully applied profile
    # with no way to find out otherwise.
    service, client = hostd[0], hostd[1]
    service.on_start()
    before = len(client.payloads(TOPICS["host_status"]))
    service.on_connected()
    assert len(client.payloads(TOPICS["host_status"])) == before + 1


# ── the two files: current-profile and last-profile ─────────────────────────


def test_the_boot_default_waits_for_obc_before_it_overwrites_the_last_run(hostd):
    # Until OBC has weighed the interrupted run, that run is what a second reset
    # needs to find on the card. The tmpfs copy describes this run at once.
    service, _, _ = hostd
    last_profile_file.write(config.LAST_PROFILE_FILE, last_profile_file.PreviousRun("FLIGHT"))

    service.on_start()

    assert read_file().profile == "FLIGHT"
    assert last_profile_file.read(config.CURRENT_PROFILE_FILE).profile == "GROUND"


def test_any_other_apply_writes_both_files(hostd):
    service, _, _ = hostd
    service.handle({"action": "apply_profile", "profile": "FLIGHT"})
    assert read_file().profile == "FLIGHT"
    assert last_profile_file.read(config.CURRENT_PROFILE_FILE).profile == "FLIGHT"


def test_a_current_profile_it_cannot_write_is_noted_not_fatal(hostd, monkeypatch, tmp_path):
    service, client, _ = hostd
    monkeypatch.setattr(config, "CURRENT_PROFILE_FILE", tmp_path)  # a directory

    result = service.handle({"action": "apply_profile", "profile": "FLIGHT"})

    assert result["ok"] is True
    assert client.last(TOPICS["host_status"])["profile"] == "FLIGHT"
    assert any("could not record the profile" in error for error in result["errors"])


# ── boot_settled ────────────────────────────────────────────────────────────


def test_boot_settled_ends_the_boot_and_records_the_run_in_progress(hostd):
    service, client, executor = hostd
    last_profile_file.write(config.LAST_PROFILE_FILE, last_profile_file.PreviousRun("FLIGHT"))
    service.on_start()
    executor.calls.clear()

    assert service.handle({"action": "boot_settled"})["ok"] is True

    status = client.last(TOPICS["host_status"])
    assert status["boot"] is False
    assert status["profile"] == "GROUND"
    assert read_file().profile == "GROUND"
    # Bookkeeping only: the platform is not touched.
    assert executor.calls == []


def test_boot_settled_twice_changes_nothing_the_second_time(hostd):
    # Once boot is false — settled already, or a profile asked for since — the
    # file describes a decision, and re-writing it from the boot apply would
    # undo that decision.
    service, client, _ = hostd
    service.on_start()
    service.handle({"action": "apply_profile", "profile": "FLIGHT"})

    assert service.handle({"action": "boot_settled"})["ok"] is True

    assert read_file().profile == "FLIGHT"
    assert client.last(TOPICS["host_status"])["boot"] is False


def test_boot_settled_before_any_profile_still_ends_the_boot(hostd):
    service, client, _ = hostd
    service._boot = True  # a boot whose apply never got as far as the note

    assert service.handle({"action": "boot_settled"})["ok"] is True

    assert client.last(TOPICS["host_status"])["boot"] is False
    assert read_file() is None


def test_boot_settled_survives_a_file_it_cannot_write(hostd, monkeypatch, tmp_path):
    service, _, _ = hostd
    service.on_start()
    monkeypatch.setattr(config, "LAST_PROFILE_FILE", tmp_path)  # a directory

    result = service.handle({"action": "boot_settled"})

    assert result["ok"] is True
    assert any("could not record the profile" in error for error in result["errors"])


# ── a HOSTD restart within one boot ─────────────────────────────────────────


def test_a_restart_within_a_boot_restores_the_run_on_the_terms_it_had(hostd, build):
    # A crash and Restart=always must not drop a trip to GROUND: the same run
    # continues, with its own deadline, label and resume count.
    first, _, _ = hostd
    first.handle(
        {
            "action": "apply_profile",
            "profile": "FLIGHT",
            "resume": True,
            "ttl_minutes": 30,
            "mission_label": "walk to work",
        }
    )

    again, client, _ = build(clock=lambda: NOW + 600)
    again.on_start()

    status = client.last(TOPICS["host_status"])
    assert status["profile"] == "FLIGHT"
    # Absolute, never a fresh term from the restart.
    assert status["ttl_expires_at"] == NOW + 30 * 60
    # Not a boot: OBC must not weigh a resume a second time.
    assert status["boot"] is False
    current = last_profile_file.read(config.CURRENT_PROFILE_FILE)
    assert current.mission_label == "walk to work"
    assert current.resume_count == 1
    assert read_file().resume_count == 1


def test_a_restored_profile_without_a_deadline_has_none(hostd, build):
    first, _, _ = hostd
    first.handle({"action": "apply_profile", "profile": "GROUND"})
    again, client, _ = build()
    again.on_start()
    status = client.last(TOPICS["host_status"])
    assert status["profile"] == "GROUND"
    assert status["ttl_expires_at"] is None
    assert status["boot"] is False


@pytest.mark.parametrize("profile", ["HOSTED", None])
def test_a_current_profile_this_build_cannot_apply_is_a_boot(hostd, profile):
    service, client, _ = hostd
    last_profile_file.write(config.CURRENT_PROFILE_FILE, last_profile_file.PreviousRun(profile))

    service.on_start()

    status = client.last(TOPICS["host_status"])
    assert status["profile"] == "GROUND"
    assert status["boot"] is True


@pytest.mark.parametrize("deadline", [float("inf"), float("nan"), "soon", True])
def test_a_restored_deadline_that_is_not_a_number_is_dropped(hostd, deadline):
    service, client, _ = hostd
    service.handle(
        {
            "action": "apply_profile",
            "profile": "FLIGHT",
            "restored": True,
            "ttl_expires_at": deadline,
        }
    )
    assert client.last(TOPICS["host_status"])["ttl_expires_at"] is None


# ── reboot ──────────────────────────────────────────────────────────────────


def test_a_reboot_is_noted_on_the_card_before_the_host_is_asked(hostd):
    # The note is the point: a FLIGHT in last-profile with no mains would make
    # the next boot resume the trip the operator just asked to get out of.
    service, client, executor = hostd
    service.handle({"action": "apply_profile", "profile": "FLIGHT"})
    executor.calls.clear()
    seen_at_reboot = []
    original = executor.run

    def run(argv, **kwargs):
        if tuple(argv) == ("systemctl", "reboot"):
            seen_at_reboot.append(read_file())
        return original(argv, **kwargs)

    executor.run = run

    result = service.handle({"action": "reboot", "params": {"reason": "ground command"}})

    assert result["ok"] is True
    assert ("systemctl", "reboot") in executor.calls
    assert seen_at_reboot[0].ended_by == "reboot"
    assert seen_at_reboot[0].profile == "FLIGHT"
    assert client.last(TOPICS["host_status"])["errors"] == []


def test_a_reboot_before_any_profile_still_reboots(hostd):
    service, _, executor = hostd
    assert service.handle({"action": "reboot"})["ok"] is True
    assert ("systemctl", "reboot") in executor.calls
    assert read_file() is None


def test_a_reboot_whose_note_cannot_be_written_is_still_carried_out(hostd, monkeypatch, tmp_path):
    # Refusing over a file would leave the satellite exactly where the operator
    # was trying to get it out of; the resume fences still stand.
    service, _, executor = hostd
    service.handle({"action": "apply_profile", "profile": "FLIGHT"})
    monkeypatch.setattr(config, "LAST_PROFILE_FILE", tmp_path)  # a directory

    result = service.handle({"action": "reboot"})

    assert result["ok"] is True
    assert ("systemctl", "reboot") in executor.calls
    assert any("could not record the reboot" in error for error in result["errors"])


def test_a_reboot_the_host_refused_is_reported(hostd):
    service, client, executor = hostd
    executor.fails = (("systemctl", "reboot"),)
    result = service.handle({"action": "reboot"})
    assert result["ok"] is False
    assert any("reboot" in error for error in client.last(TOPICS["host_status"])["errors"])


# ── request_id ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("request_id", ["a" * 65, "has space", "line\nbreak", 7, ""])
def test_a_malformed_request_id_is_dropped_and_the_action_still_runs(hostd, caplog, request_id):
    # It would otherwise reach the log verbatim — and a newline in a root
    # service's log is a forged line.
    service, client, _ = hostd
    with caplog.at_level("WARNING"):
        result = service.handle(
            {"action": "apply_profile", "profile": "FLIGHT", "request_id": request_id}
        )
    assert result["ok"] is True
    assert "malformed request_id" in caplog.text
    assert client.last(TOPICS["host_status"])["profile"] == "FLIGHT"


def test_a_well_formed_request_id_is_not_remarked_on(hostd, caplog):
    service, _, _ = hostd
    with caplog.at_level("WARNING"):
        service.handle({"action": "clear_resume", "request_id": "cli-1700000000.5:abc_-"})
    assert "malformed request_id" not in caplog.text


# ── the worker thread ───────────────────────────────────────────────────────


def test_broker_actions_are_handled_synchronously_by_default(hostd):
    service, client, _ = hostd
    client.deliver(TOPICS["host_command"], {"action": "apply_profile", "profile": "FLIGHT"})
    assert service._inbox.empty()
    assert client.last(TOPICS["host_status"])["profile"] == "FLIGHT"


def test_with_a_worker_broker_actions_leave_pahos_thread_at_once(build):
    # An apply can hold the thread for minutes; past the broker's keepalive
    # that would cost HOSTD its connection and announce its last will.
    service, client, _ = build(worker=True)
    service.on_start()
    worker = service._worker
    assert worker is not None and worker.is_alive()

    client.deliver(TOPICS["host_command"], {"action": "apply_profile", "profile": "FLIGHT"})
    service.on_stop()  # the sentinel queues behind the action, so it still runs
    worker.join(timeout=5)

    assert not worker.is_alive()
    assert client.last(TOPICS["host_status"])["profile"] == "FLIGHT"


def test_stopping_without_a_worker_queues_nothing(hostd):
    service, _, _ = hostd
    service.on_stop()
    assert service._inbox.empty()


def test_the_entry_point_runs_hostd_with_its_worker(monkeypatch):
    from cubesat.hostd import __main__ as entry

    built = {}

    class Fake:
        def __init__(self, **kwargs):
            built.update(kwargs)

        def run(self):
            built["ran"] = True

    monkeypatch.setattr(entry, "HostdService", Fake)
    monkeypatch.setattr(entry, "setup_logging", lambda _name: None)
    entry.main()
    assert built == {"worker": True, "ran": True}


# ── command results ─────────────────────────────────────────────────────────


def results(client):
    return client.payloads(TOPICS["command_result"])


def test_a_relayed_restart_is_answered_once_systemd_has(hostd):
    service, client, _ = hostd
    service.handle({"action": "apply_profile", "profile": "GROUND"})
    service.handle(
        {"action": "restart_service", "request_id": "ui-1", "params": {"service": "adcs"}}
    )
    [answer] = results(client)
    assert answer["request_id"] == "ui-1"
    assert answer["command"] == "restart_service"
    assert answer["service"] == "hostd"
    assert answer["status"] == "done"
    assert answer["message"] == "adcs restarted"


def test_a_refused_restart_is_answered_with_the_reason(hostd):
    service, client, _ = hostd
    service.handle(
        {"action": "restart_service", "request_id": "ui-2", "params": {"service": "telegram"}}
    )
    [answer] = results(client)
    assert answer["status"] == "failed"
    assert "unknown service 'telegram'" in answer["message"]


def test_an_applied_profile_is_answered_with_its_name(hostd):
    service, client, _ = hostd
    service.handle({"action": "apply_profile", "profile": "GROUND", "request_id": "ui-3"})
    [answer] = results(client)
    assert (answer["command"], answer["status"]) == ("set_profile", "done")
    assert answer["message"].startswith("profile GROUND applied")


def test_a_reboot_answers_before_the_host_goes(hostd):
    service, client, _ = hostd
    service.handle({"action": "reboot", "request_id": "ui-4"})
    [answer] = results(client)
    assert (answer["command"], answer["status"]) == ("reboot", "done")
    assert answer["message"].startswith("rebooting now")


def test_actions_obc_takes_on_its_own_are_not_answered(hostd):
    # No request_id: a boot, a TTL, a descent. Nobody at a console asked.
    service, client, _ = hostd
    service.handle({"action": "apply_profile", "profile": "GROUND"})
    service.handle({"action": "set_governor", "governor": "powersave", "request_id": "x-1"})
    assert results(client) == []


def test_a_done_that_left_a_note_says_so(hostd, tmp_path, monkeypatch):
    # The profile applied, the bookkeeping file did not: done, with the reason.
    service, client, _ = hostd
    monkeypatch.setattr(config, "LAST_PROFILE_FILE", tmp_path)
    service.handle({"action": "reboot", "request_id": "ui-5"})
    service.handle({"action": "apply_profile", "profile": "GROUND", "request_id": "ui-6"})
    answer = results(client)[-1]
    assert answer["status"] == "done"
    assert answer["message"].startswith("profile GROUND applied (")
