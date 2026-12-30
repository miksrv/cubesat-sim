"""The four commands, against a fake broker and a real database file.

What is asserted is the text an operator reads and the exit code a script sees,
because those are the whole of what this program is: it has no state of its own
and every decision it reports belongs to the satellite.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from cubesat.cli.commands import mission as mission_cmd
from cubesat.cli.commands import profile as profile_cmd
from cubesat.cli.commands import status as status_cmd
from cubesat.cli.session import Session
from cubesat.common import config, last_profile, profiles
from cubesat.common.states import EndReason, Profile
from cubesat.common.topics import TOPICS
from cubesat.dhs import schema
from cubesat.dhs.missions import MissionStore

LOG = logging.getLogger("test-cli")


@pytest.fixture
def session(fake_client):
    with Session(client=fake_client, collect_window=0.01, apply_timeout=0.05) as live:
        yield live


@pytest.fixture
def answered(monkeypatch, fake_client):
    """HOSTD answering the next command, whose request id is fixed here."""
    monkeypatch.setattr("cubesat.cli.session.uuid.uuid4", lambda: SimpleNamespace(hex="0" * 32))

    def deliver(status, message="said"):
        fake_client.deliver(
            TOPICS["command_result"],
            {"request_id": "cli-00000000", "status": status, "message": message},
        )

    return deliver


def text(lines: list[str]) -> str:
    return "\n".join(lines)


# ── profile ─────────────────────────────────────────────────────────────────


def test_profile_reports_what_the_platform_achieved(session, fake_client):
    fake_client.deliver(TOPICS["host_status"], {"profile": "GROUND", "profile_requested": "GROUND"})
    fake_client.deliver(TOPICS["obc_status"], {"status": "NOMINAL", "cadence_scale": 1.0})
    fake_client.deliver(
        TOPICS["dhs_status"],
        {"recording": True, "mission": {"id": 11, "label": "walk to work", "rows": 42}},
    )

    code, lines = profile_cmd.show(session)

    assert code == 0
    assert "Profile:       GROUND" in text(lines)
    assert "Mission state: NOMINAL" in text(lines)
    assert "mission 11 — walk to work (42 rows)" in text(lines)


def test_profile_says_when_a_switch_only_half_applied(session, fake_client):
    # The difference between achieved and requested is the whole debugging story
    # of a failed switch, so it is the thing printed rather than smoothed over.
    fake_client.deliver(
        TOPICS["host_status"],
        {"profile": "MAINTENANCE", "profile_requested": "GROUND", "errors": ["hostapd failed"]},
    )
    fake_client.deliver(TOPICS["obc_status"], {"status": "NOMINAL"})

    _code, lines = profile_cmd.show(session)

    assert "a switch to GROUND did not fully apply" in text(lines)
    assert "hostapd failed" in text(lines)


def test_profile_with_nothing_published_says_so_rather_than_idle(session):
    # Both statuses are retained and published in every profile, so silence is
    # not "the satellite is idle" — it is nobody home.
    code, lines = profile_cmd.show(session)
    assert code == 1
    assert "Nothing has published a status" in text(lines)


def test_a_typo_is_refused_from_this_disk(session):
    wanted, complaints = profile_cmd.resolve(profiles.load(), "MARS")
    assert wanted is None
    assert "Unknown profile 'MARS'" in text(complaints)


def test_a_profile_this_deployment_does_not_define_is_refused_too():
    trimmed = profiles.load()
    del trimmed.profiles[Profile.MAINTENANCE]
    wanted, complaints = profile_cmd.resolve(trimmed, "maintenance")
    assert wanted is None
    assert "not defined in this deployment" in text(complaints)


def test_switching_publishes_the_command_and_confirms_from_host_status(
    session, fake_client, answered
):
    answered("done")
    fake_client.deliver(
        TOPICS["host_status"], {"profile": "FLIGHT", "profile_requested": "FLIGHT", "errors": []}
    )

    code, lines = profile_cmd.switch(session, Profile.FLIGHT, ttl_minutes=480, mission_label="walk")

    assert code == 0
    assert "FLIGHT applied." in text(lines)
    published = fake_client.payloads(TOPICS["command"])[-1]
    assert published["command"] == "set_profile"
    assert published["params"] == {
        "profile": "FLIGHT",
        "ttl_minutes": 480,
        "mission_label": "walk",
    }


def test_switching_without_a_ttl_sends_none_so_the_profile_s_own_applies(session, fake_client):
    # The satellite's own default is the right answer: FLIGHT carries 600
    # minutes, which is the strap on a trip somebody forgot to end.
    fake_client.deliver(
        TOPICS["host_status"], {"profile": "GROUND", "profile_requested": "GROUND", "errors": []}
    )
    profile_cmd.switch(session, Profile.GROUND)
    assert fake_client.payloads(TOPICS["command"])[-1]["params"] == {"profile": "GROUND"}


def test_a_switch_that_only_half_applied_is_not_a_success(
    session, fake_client, answered
):
    answered("failed")
    fake_client.deliver(
        TOPICS["host_status"],
        {"profile": "MAINTENANCE", "profile_requested": "GROUND", "errors": ["hostapd failed"]},
    )

    code, lines = profile_cmd.switch(session, Profile.GROUND)

    assert code == 1
    assert "applied only in part" in text(lines)
    assert "hostapd failed" in text(lines)


def test_a_status_from_before_the_switch_is_not_its_answer(session, fake_client):
    # Re-applying the active profile: the retained status already names it.
    fake_client.deliver(
        TOPICS["host_status"], {"profile": "GROUND", "profile_requested": "GROUND", "errors": []}
    )
    code, lines = profile_cmd.switch(session, Profile.GROUND)
    assert code == 1
    assert "No answer from the satellite" in text(lines)


def test_a_switch_obc_refused_says_why(session, answered):
    answered("refused", "unknown profile")
    assert profile_cmd.switch(session, Profile.GROUND) == (1, ["Refused: unknown profile."])


def test_a_switch_nobody_answered_names_the_logs_to_read(session, fake_client):
    code, lines = profile_cmd.switch(session, Profile.GROUND)
    assert code == 1
    assert "No answer from the satellite" in text(lines)
    assert "journalctl" in text(lines)
    # It was published even so: the command may well have been acted on.
    assert fake_client.payloads(TOPICS["command"])[-1]["command"] == "set_profile"


def test_a_ttl_that_was_armed_is_reported_back(
    session, fake_client, answered
):
    answered("done")
    fake_client.deliver(
        TOPICS["host_status"],
        {
            "profile": "FLIGHT",
            "profile_requested": "FLIGHT",
            "errors": [],
            "ttl_expires_at": 1_700_000_000.0,
        },
    )
    _code, lines = profile_cmd.switch(session, Profile.FLIGHT)
    assert "Returns to the default profile at" in text(lines)


def test_profile_reports_a_ttl_that_is_running_out(session, fake_client):
    fake_client.deliver(
        TOPICS["host_status"],
        {"profile": "FLIGHT", "profile_requested": "FLIGHT", "ttl_expires_at": 1_700_000_000.0},
    )
    fake_client.deliver(TOPICS["obc_status"], {"status": "NOMINAL"})
    _code, lines = profile_cmd.show(session)
    assert "TTL:" in text(lines)


def test_profile_says_the_recorder_is_idle_rather_than_missing(session, fake_client):
    # DHS runs in GROUND and GROUND and deliberately records nothing there, so
    # "running but not recording" is a normal state with its own words.
    fake_client.deliver(TOPICS["host_status"], {"profile": "GROUND", "profile_requested": "GROUND"})
    fake_client.deliver(TOPICS["obc_status"], {"status": "NOMINAL"})
    fake_client.deliver(TOPICS["dhs_status"], {"recording": False, "mission": None})
    _code, lines = profile_cmd.show(session)
    assert "Recording:     no" in text(lines)


def test_profile_with_only_obc_published_still_answers(session, fake_client):
    # HOSTD publishes nothing until its first profile is applied — deliberately,
    # because an empty host_status reads to OBC as a fault.
    fake_client.deliver(TOPICS["obc_status"], {"status": "BOOT"})
    code, lines = profile_cmd.show(session)
    assert code == 0
    assert "HOSTD has published nothing" in text(lines)


# ── status ──────────────────────────────────────────────────────────────────


def test_status_reads_the_host_metrics_off_the_published_row(session, fake_client, tmp_path):
    # The point of cubesat/dhs/telemetry: CPU, RAM and disk exist in no status
    # message, and before that topic this command could not answer at all in the
    # profiles that record nothing.
    fake_client.deliver(
        TOPICS["obc_status"],
        {"status": "NOMINAL", "profile": "GROUND", "subsystems": {"watched": ["eps"], "lost": []}},
    )
    fake_client.deliver(TOPICS["eps_status"], {"battery_percent": 72.4, "voltage": 3.905})
    fake_client.deliver(TOPICS["comms_status"], {"lora_listening": True, "beacon_enabled": False})
    fake_client.deliver(
        TOPICS["dhs_telemetry"],
        {
            "row": {
                "cpu_percent": 34.0,
                "ram_percent": 52.0,
                "disk_percent": 41.0,
                "uptime_seconds": 7200.0,
                "cpu_temperature": 48.2,
                "temperature": 27.9,
                "fix": 1,
                "satellites": 9,
            }
        },
    )

    code, lines = status_cmd.show(session)
    body = text(lines)

    assert code == 0
    assert "cpu 34%, ram 52%, disk 41%, up 2.0h, 48.2°C" in body
    assert "72.4%, 3.905 V, on battery" in body
    assert "fix, 9 satellites" in body
    assert "all reporting" in body


def test_status_distinguishes_a_quiet_radio_from_a_deaf_one(session, fake_client):
    # GROUND and GROUND start the beacon off deliberately, so "quiet" has to read as
    # a setting rather than as a fault.
    fake_client.deliver(TOPICS["obc_status"], {"status": "NOMINAL", "profile": "GROUND"})
    fake_client.deliver(TOPICS["comms_status"], {"lora_listening": True, "beacon_enabled": False})
    _code, lines = status_cmd.show(session)
    assert "listening only (beacon off)" in text(lines)

    fake_client.deliver(TOPICS["comms_status"], {"lora_listening": False, "beacon_enabled": False})
    _code, lines = status_cmd.show(session)
    assert "this profile does not use the radio" in text(lines)


def test_status_names_the_subsystems_obc_declared_lost(session, fake_client):
    fake_client.deliver(
        TOPICS["obc_status"],
        {
            "status": "SAFE",
            "profile": "GROUND",
            "subsystems": {"watched": ["adcs", "eps"], "lost": ["adcs"]},
        },
    )
    _code, lines = status_cmd.show(session)
    assert "LOST: adcs" in text(lines)


def test_status_reports_the_profile_before_the_last_boot(
    session, fake_client, tmp_path, monkeypatch
):
    # HOSTD writes it, and it answers the question no live topic can: what was
    # it doing when it died? The satellite reads it for one narrow purpose —
    # resuming an interrupted FLIGHT, and only after measuring that there is no
    # mains — so what is printed is the evidence that rule was given.
    path = tmp_path / "last-profile"
    path.write_text("FLIGHT\n")
    monkeypatch.setattr(config, "LAST_PROFILE_FILE", path)
    fake_client.deliver(TOPICS["obc_status"], {"status": "STANDBY", "profile": "MAINTENANCE"})

    _code, lines = status_cmd.show(session)

    assert "Before this boot: FLIGHT" in text(lines)


def test_status_reports_the_mission_and_the_resumes_behind_this_boot(
    session, fake_client, tmp_path, monkeypatch
):
    path = tmp_path / "last-profile"
    last_profile.write(
        path,
        last_profile.PreviousRun(
            profile="FLIGHT", mission_label="walk to work", resume_count=2
        ),
    )
    monkeypatch.setattr(config, "LAST_PROFILE_FILE", path)
    fake_client.deliver(TOPICS["obc_status"], {"status": "STANDBY", "profile": "MAINTENANCE"})

    _code, lines = status_cmd.show(session)

    assert "Before this boot: FLIGHT (walk to work), 2 resume(s) in a row" in text(lines)


def test_status_reports_a_resumed_trip(session, fake_client, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LAST_PROFILE_FILE", tmp_path / "absent")
    fake_client.deliver(
        TOPICS["obc_status"],
        {
            "status": "NOMINAL",
            "profile": "FLIGHT",
            "boot": {"at": 1.0, "previous": "FLIGHT", "resumed": True, "reason": None},
        },
    )
    _code, lines = status_cmd.show(session)
    assert "This boot: resumed FLIGHT after a reset" in text(lines)


def test_status_reports_a_refusal_to_resume_with_its_reason(
    session, fake_client, tmp_path, monkeypatch
):
    # The half an operator most needs: it woke up, it knew what it had been
    # doing, and it decided not to.
    monkeypatch.setattr(config, "LAST_PROFILE_FILE", tmp_path / "absent")
    fake_client.deliver(
        TOPICS["obc_status"],
        {
            "status": "STANDBY",
            "profile": "MAINTENANCE",
            "boot": {"at": 1.0, "previous": "FLIGHT", "resumed": False, "reason": "loop"},
        },
    )
    _code, lines = status_cmd.show(session)
    assert "This boot: did not resume FLIGHT (loop)" in text(lines)


def test_status_says_nothing_about_a_boot_that_interrupted_nothing(
    session, fake_client, tmp_path, monkeypatch
):
    monkeypatch.setattr(config, "LAST_PROFILE_FILE", tmp_path / "absent")
    fake_client.deliver(
        TOPICS["obc_status"],
        {
            "status": "STANDBY",
            "profile": "MAINTENANCE",
            "boot": {"at": 1.0, "previous": None, "resumed": False, "reason": "profile"},
        },
    )
    _code, lines = status_cmd.show(session)
    assert "This boot" not in text(lines)


def test_status_says_nothing_about_a_last_profile_file_that_is_absent(
    session, fake_client, tmp_path, monkeypatch
):
    monkeypatch.setattr(config, "LAST_PROFILE_FILE", tmp_path / "absent")
    fake_client.deliver(TOPICS["obc_status"], {"status": "STANDBY", "profile": "MAINTENANCE"})
    _code, lines = status_cmd.show(session)
    assert "Before this boot" not in text(lines)


def test_status_with_no_obc_says_which_unit_to_look_at(session):
    code, lines = status_cmd.show(session)
    assert code == 1
    assert "cubesat@obc" in text(lines)


def test_status_reports_the_charge_rate_when_the_gauge_gives_one(session, fake_client):
    # An operator checks the level, the voltage and the rate side by side. The
    # rate here is the one the old gauge driver reported forever (V12, closed
    # 2026-09-01: it was 0xFFFF decoded, not a measurement).
    fake_client.deliver(TOPICS["obc_status"], {"status": "NOMINAL", "profile": "GROUND"})
    fake_client.deliver(
        TOPICS["eps_status"],
        {"battery_percent": 66.1, "voltage": 3.92, "external_power": True, "charge_rate": -0.208},
    )
    _code, lines = status_cmd.show(session)
    assert "on mains" in text(lines)
    assert "-0.21 %/h" in text(lines)


def test_status_reports_how_long_the_pack_has_left(session, fake_client):
    # The one place this is visible in FLIGHT, where there is no dashboard: the
    # CLI is a thin MQTT client and works with mosquitto and nothing else.
    fake_client.deliver(TOPICS["obc_status"], {"status": "NOMINAL", "profile": "FLIGHT"})
    fake_client.deliver(
        TOPICS["eps_status"],
        {
            "battery_percent": 48.0,
            "voltage": 3.75,
            "external_power": False,
            "charge_rate": -24.5,
            "time_to_empty_sec": 7020.0,
        },
    )
    _code, lines = status_cmd.show(session)
    assert "1.9 h to empty" in text(lines)


def test_status_reports_how_long_a_charge_has_left(session, fake_client):
    fake_client.deliver(TOPICS["obc_status"], {"status": "NOMINAL", "profile": "MAINTENANCE"})
    fake_client.deliver(
        TOPICS["eps_status"],
        {
            "battery_percent": 50.8,
            "voltage": 3.85,
            "external_power": True,
            "charge_rate": 3.28,
            "time_to_full_sec": 61200.0,
        },
    )
    _code, lines = status_cmd.show(session)
    # Seventeen hours, which is what +3 %/h into this pack actually means and
    # the number that made the charging problem legible in the first place.
    assert "17.0 h to full" in text(lines)


def test_status_reports_the_recorder_writing_and_the_card_it_writes_to(session, fake_client):
    fake_client.deliver(TOPICS["obc_status"], {"status": "NOMINAL", "profile": "FLIGHT"})
    fake_client.deliver(
        TOPICS["dhs_status"],
        {
            "recording": True,
            "mission": {"id": 12, "label": "2026-09-01 07:12", "rows": 8},
            "db_size_bytes": 5_242_880,
        },
    )
    _code, lines = status_cmd.show(session)
    assert "mission 12 — 2026-09-01 07:12, 8 rows, 5.0 MB on the card" in text(lines)


def test_status_calls_a_running_recorder_that_records_nothing_idle(session, fake_client):
    fake_client.deliver(TOPICS["obc_status"], {"status": "NOMINAL", "profile": "GROUND"})
    fake_client.deliver(TOPICS["dhs_status"], {"recording": False, "mission": None})
    _code, lines = status_cmd.show(session)
    assert "Recorder:  idle" in text(lines)


def test_status_says_no_fix_rather_than_zero_coordinates(session, fake_client):
    # The receiver reports no fix as tidy zeros, and 0,0 is a real place in the
    # Gulf of Guinea.
    fake_client.deliver(TOPICS["obc_status"], {"status": "NOMINAL", "profile": "FLIGHT"})
    fake_client.deliver(TOPICS["dhs_telemetry"], {"row": {"fix": 0, "temperature": 21.0}})
    _code, lines = status_cmd.show(session)
    assert "no fix" in text(lines)


def test_status_says_when_a_profile_expects_no_subsystems(session, fake_client):
    # MAINTENANCE watches EPS alone; MAINTENANCE watches nothing, and an empty list
    # there is correct rather than a fault.
    fake_client.deliver(
        TOPICS["obc_status"],
        {"status": "STANDBY", "profile": "MAINTENANCE", "subsystems": {"watched": [], "lost": []}},
    )
    _code, lines = status_cmd.show(session)
    assert "none expected in this profile" in text(lines)


def test_status_without_a_published_row_says_so_instead_of_inventing_metrics(session, fake_client):
    fake_client.deliver(TOPICS["obc_status"], {"status": "BOOT", "profile": "MAINTENANCE"})
    _code, lines = status_cmd.show(session)
    assert "DHS has published no row yet" in text(lines)
    assert "Sensors:   -" in text(lines)


# ── mission list ────────────────────────────────────────────────────────────


def test_our_own_database_is_no_mismatch(tmp_path):
    path = tmp_path / "comms.db"
    path.write_bytes(b"")
    assert mission_cmd.owner_mismatch(path) is None


def test_an_absent_database_belongs_to_nobody(tmp_path):
    # Nothing recorded, nothing to protect: `listing` reports the absence
    # itself, without creating the file it is reporting on.
    assert mission_cmd.owner_mismatch(tmp_path / "absent.db") is None


def test_somebody_elses_database_is_named_by_its_owner(tmp_path, monkeypatch):
    path = tmp_path / "comms.db"
    path.write_bytes(b"")
    uid = path.stat().st_uid
    monkeypatch.setattr(
        mission_cmd.pwd, "getpwuid", lambda u: SimpleNamespace(pw_name=f"user{u}")
    )
    assert mission_cmd.owner_mismatch(path, geteuid=lambda: uid + 1) == f"user{uid}"


def test_an_owner_with_no_passwd_entry_is_named_by_number(tmp_path, monkeypatch):
    path = tmp_path / "comms.db"
    path.write_bytes(b"")
    uid = path.stat().st_uid

    def unknown(_uid):
        raise KeyError(_uid)

    monkeypatch.setattr(mission_cmd.pwd, "getpwuid", unknown)
    # `#uid` is the spelling sudo -u accepts for a numeric id.
    assert mission_cmd.owner_mismatch(path, geteuid=lambda: uid + 1) == f"#{uid}"


def test_mission_list_reads_the_card_directly(tmp_path):
    # Not over HTTP: the dashboard service does not run in FLIGHT at all, which
    # is exactly the profile whose missions somebody wants to list afterwards.
    path = tmp_path / "comms.db"
    conn = schema.connect(path, LOG)
    store = MissionStore(conn, LOG)
    walk = store.open("FLIGHT", "walk to work")
    conn.execute(
        "INSERT INTO telemetry (timestamp, mission_id, lat, lon, fix) VALUES (?, ?, ?, ?, ?)",
        ("2026-08-24T07:00:00Z", walk.id, 55.75, 37.61, 1),
    )
    conn.commit()
    store.close(walk.id, EndReason.PROFILE_CHANGE)
    conn.close()

    code, lines = mission_cmd.listing(database=path)

    assert code == 0
    assert "1 mission(s)" in text(lines)
    assert "#1 · walk to work · FLIGHT" in text(lines)
    assert "profile_change" in text(lines)


def test_an_empty_archive_is_not_an_error(tmp_path):
    # A satellite that has never left the desk has no missions, and a
    # demonstration deliberately records none.
    code, lines = mission_cmd.listing(database=tmp_path / "absent.db")
    assert code == 0
    assert "No missions recorded" in text(lines)


def test_a_long_archive_is_trimmed_with_a_note(tmp_path):
    path = tmp_path / "comms.db"
    conn = schema.connect(path, LOG)
    store = MissionStore(conn, LOG)
    for _ in range(4):
        store.open("GROUND")
    conn.close()

    code, lines = mission_cmd.listing(database=path, limit=2)

    assert code == 0
    assert "and 2 older" in text(lines)
    assert len([line for line in lines if line.startswith("  #")]) == 2


def test_all_shows_every_mission(tmp_path):
    path = tmp_path / "comms.db"
    conn = schema.connect(path, LOG)
    store = MissionStore(conn, LOG)
    for _ in range(3):
        store.open("GROUND")
    conn.close()

    _code, lines = mission_cmd.listing(database=path, limit=0)

    assert len([line for line in lines if line.startswith("  #")]) == 3


def test_a_mission_still_open_says_so(tmp_path):
    path = tmp_path / "comms.db"
    conn = schema.connect(path, LOG)
    MissionStore(conn, LOG).open("FLIGHT")
    conn.close()

    _code, lines = mission_cmd.listing(database=path)

    assert "still open" in text(lines)


def test_a_purged_mission_is_listed_as_purged_not_as_empty(tmp_path):
    # Retention drops the detail and keeps the row: a trip that happened stays
    # listed, and an empty chart for it would be a lie.
    path = tmp_path / "comms.db"
    conn = schema.connect(path, LOG)
    store = MissionStore(conn, LOG)
    mission = store.open("FLIGHT", "old walk")
    store.close(mission.id, EndReason.SHUTDOWN)
    conn.execute(
        "UPDATE missions SET purged_at = ? WHERE id = ?", ("2026-09-29T00:00:00Z", mission.id)
    )
    conn.commit()
    conn.close()

    _code, lines = mission_cmd.listing(database=path)

    assert "detail purged" in text(lines)
