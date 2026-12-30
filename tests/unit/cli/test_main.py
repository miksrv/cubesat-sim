"""The command line itself: parsing, dispatch and the exit codes a script sees.

Three codes, and the middle one is the interesting one: ``0`` the thing was done
or the question answered, ``1`` the satellite did not answer or answered badly,
``2`` the command line was wrong. A profile that applied only in part is ``1`` —
it says what happened, and it is not a success.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from cubesat.cli import main as cli
from cubesat.cli.session import BrokerUnavailable, Session
from cubesat.common.profiles import ProfileError
from cubesat.common.topics import TOPICS


@pytest.fixture
def broker(monkeypatch, fake_client):
    """Make `main` talk to the fake client, with waits short enough to test."""

    def build(**_kwargs):
        return Session(client=fake_client, collect_window=0.01, apply_timeout=0.05)

    monkeypatch.setattr(cli, "Session", build)
    return fake_client


def answer(broker, monkeypatch, command, status, message):
    """HOSTD's answer to the next command, whose request id is fixed here."""
    monkeypatch.setattr("cubesat.cli.session.uuid.uuid4", lambda: SimpleNamespace(hex="0" * 32))
    broker.deliver(
        TOPICS["command_result"],
        {"request_id": "cli-00000000", "command": command, "status": status, "message": message},
    )


# ── the TTL a person types ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("typed", "minutes"),
    [("8h", 480), ("45m", 45), ("90", 90), ("2H", 120)],
)
def test_a_ttl_is_read_in_the_units_a_person_thinks_in(typed, minutes):
    # "the walk takes an hour, give it two" — converted here because
    # `ttl_minutes` is what the wire carries.
    assert cli._ttl_minutes(typed) == minutes


@pytest.mark.parametrize("typed", ["8x", "later", "", "-5", "0", "0h"])
def test_a_ttl_that_is_not_a_duration_is_refused_before_anything_is_published(typed):
    with pytest.raises(Exception, match="expected 8h|zero"):
        cli._ttl_minutes(typed)


# ── dispatch ────────────────────────────────────────────────────────────────


def test_no_arguments_prints_the_help_and_is_not_a_success(capsys):
    assert cli.main([]) == 2
    assert "profile" in capsys.readouterr().out


def test_a_typo_in_a_profile_needs_no_broker_at_all(capsys):
    # Being told "no such profile" must not require a reachable satellite.
    assert cli.main(["profile", "MARS"]) == 2
    assert "Unknown profile" in capsys.readouterr().err


def test_mission_list_needs_no_broker_either(monkeypatch, capsys):
    # The archive is on this disk, and a broker that has fallen over is exactly
    # when the last trip is the thing being investigated.
    def explode(**_kwargs):
        raise AssertionError("mission list must not open a session")

    monkeypatch.setattr(cli, "Session", explode)
    assert cli.main(["mission", "list"]) == 0
    assert "mission" in capsys.readouterr().out.lower()


def test_mission_list_reruns_itself_as_the_owner_of_the_database(monkeypatch, capsys):
    # SQLite leaves -wal/-shm beside the file owned by whoever *reads* it, and
    # the recorder cannot write a sidecar the operator owns (2026-09-03). So the
    # command becomes the owner rather than opening the file as anybody else.
    monkeypatch.setattr(cli.mission_cmd, "owner_mismatch", lambda _path: "cubesat")
    monkeypatch.setattr(cli.shutil, "which", lambda _name: "/usr/bin/sudo")
    calls = []
    monkeypatch.setattr(cli.os, "execvp", lambda file, args: calls.append((file, args)))

    assert cli.main(["mission", "list", "--all"]) == 1

    ((file, args),) = calls
    assert file == "/usr/bin/sudo"
    assert args[:4] == ["/usr/bin/sudo", "-u", "cubesat", "--"]
    # This interpreter and this module, never `cubesat` off sudo's PATH: the
    # account it becomes may resolve that name to something else entirely.
    assert args[4:7] == [cli.sys.executable, "-m", "cubesat.cli.main"]
    assert args[-3:] == ["mission", "list", "--all"]
    assert "belongs to cubesat; re-running as cubesat" in capsys.readouterr().err


def test_without_sudo_somebody_elses_database_is_refused_not_opened(monkeypatch, capsys):
    monkeypatch.setattr(cli.mission_cmd, "owner_mismatch", lambda _path: "cubesat")
    monkeypatch.setattr(cli.shutil, "which", lambda _name: None)
    monkeypatch.setattr(
        cli.mission_cmd, "listing", lambda **_: pytest.fail("the database must not be opened")
    )

    assert cli.main(["mission", "list"]) == 1
    err = capsys.readouterr().err
    assert "belongs to cubesat" in err and "-wal/-shm" in err


def test_a_rerun_that_cannot_start_is_reported(monkeypatch, capsys):
    monkeypatch.setattr(cli.mission_cmd, "owner_mismatch", lambda _path: "cubesat")
    monkeypatch.setattr(cli.shutil, "which", lambda _name: "/usr/bin/sudo")

    def refuse(_file, _args):
        raise OSError("exec format error")

    monkeypatch.setattr(cli.os, "execvp", refuse)
    assert cli.main(["mission", "list"]) == 1
    assert "could not re-run as cubesat: exec format error" in capsys.readouterr().err


def test_mission_without_a_subcommand_is_a_usage_error(capsys):
    assert cli.main(["mission"]) == 2
    assert "usage: cubesat mission list" in capsys.readouterr().err


def test_a_profiles_file_that_will_not_load_is_reported_not_raised(monkeypatch, capsys):
    # A typo in profiles.yaml is an operator's problem, and a traceback is a
    # worse way to be told about it than a sentence.
    def explode():
        raise ProfileError("profiles.yaml: GROUND: unknown key 'downlnk'")

    monkeypatch.setattr(cli.profiles_module, "load", explode)
    assert cli.main(["profile", "demo"]) == 1
    assert "cannot read the profile definitions" in capsys.readouterr().err


def test_an_unreachable_broker_says_what_to_check(monkeypatch, capsys):
    def refuse(**_kwargs):
        raise BrokerUnavailable("cannot reach the broker at localhost:1883")

    monkeypatch.setattr(cli, "Session", refuse)
    assert cli.main(["status"]) == 1
    assert "systemctl status mosquitto" in capsys.readouterr().err


def test_profile_with_no_name_shows_the_platform(broker, capsys):
    broker.deliver(TOPICS["host_status"], {"profile": "GROUND", "profile_requested": "GROUND"})
    broker.deliver(TOPICS["obc_status"], {"status": "NOMINAL"})
    assert cli.main(["profile"]) == 0
    assert "GROUND" in capsys.readouterr().out


def test_profile_with_a_name_publishes_the_switch(broker, monkeypatch):
    answer(broker, monkeypatch, "set_profile", "done", "profile FLIGHT applied")
    broker.deliver(
        TOPICS["host_status"], {"profile": "FLIGHT", "profile_requested": "FLIGHT", "errors": []}
    )
    assert cli.main(["profile", "flight", "--ttl", "8h", "--mission", "walk to work"]) == 0
    published = broker.payloads(TOPICS["command"])[-1]
    assert published["params"] == {
        "profile": "FLIGHT",
        "ttl_minutes": 480,
        "mission_label": "walk to work",
    }


def test_status_prints_to_stdout_and_returns_zero(broker, capsys):
    broker.deliver(TOPICS["obc_status"], {"status": "NOMINAL", "profile": "GROUND"})
    assert cli.main(["status"]) == 0
    assert "State:" in capsys.readouterr().out


def test_a_failure_goes_to_stderr_so_a_script_can_separate_them(broker, capsys):
    assert cli.main(["status"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "cubesat@obc" in captured.err


# ── the beacon ──────────────────────────────────────────────────────────────


def test_beacon_on_asks_for_it_and_confirms_from_comms(broker, monkeypatch, capsys):
    answer(broker, monkeypatch, "set_comms_config", "done", "beacon on")
    broker.deliver(TOPICS["comms_status"], {"beacon_enabled": True, "lora_listening": True})
    assert cli.main(["beacon", "on"]) == 0
    assert broker.payloads(TOPICS["command"])[-1]["params"] == {"beacon_enabled": True}
    assert "Beacon on." in capsys.readouterr().out


def test_the_old_verb_still_works_from_a_shell_history(broker, monkeypatch):
    # `lora on|off` was renamed to `beacon` on 2026-09-01, because turning it off
    # never turned the radio off. The old spelling is an alias, not in the help:
    # a command that worked last week should not answer "unknown".
    answer(broker, monkeypatch, "set_comms_config", "done", "beacon off")
    assert cli.main(["lora", "off"]) == 0
    assert broker.payloads(TOPICS["command"])[-1]["params"] == {"beacon_enabled": False}


def test_beacon_in_a_profile_without_a_radio_says_why_it_cannot(broker, monkeypatch, capsys):
    answer(broker, monkeypatch, "set_comms_config", "done", "beacon on")
    broker.deliver(TOPICS["comms_status"], {"beacon_enabled": False, "lora_listening": False})
    assert cli.main(["beacon", "on"]) == 1
    assert "does not use the radio" in capsys.readouterr().err


def test_a_retained_status_does_not_pass_for_an_answer(broker, capsys):
    # MAINTENANCE: COMMS is stopped, and what it last said is still on the broker.
    broker.deliver(TOPICS["comms_status"], {"beacon_enabled": True, "lora_listening": True})
    assert cli.main(["beacon", "on"]) == 1
    assert "cubesat@comms" in capsys.readouterr().err


def test_a_refused_beacon_change_says_why(broker, monkeypatch, capsys):
    answer(broker, monkeypatch, "set_comms_config", "refused", "not now")
    assert cli.main(["beacon", "on"]) == 1
    assert "not now" in capsys.readouterr().err


def test_the_help_leads_with_beacon_and_shows_the_old_name_as_an_alias(capsys):
    # argparse prints it as `beacon (lora)`, which is the honest rendering: the
    # verb to learn is first, and somebody typing the old one is not left
    # wondering whether it still exists.
    cli.main([])
    printed = capsys.readouterr().out
    assert "beacon (lora)" in printed


# ── restart ─────────────────────────────────────────────────────────────────


def test_restart_goes_through_hostd_rather_than_around_it(broker, monkeypatch, capsys):
    # `sudo systemctl restart cubesat@adcs` does the same thing without a broker.
    # Going through HOSTD is what puts the action in the same log and past the
    # same allowlist.
    answer(broker, monkeypatch, "restart_service", "done", "adcs restarted")
    assert cli.main(["restart", "adcs"]) == 0
    published = broker.payloads(TOPICS["command"])[-1]
    assert published["command"] == "restart_service"
    assert published["params"] == {"service": "adcs"}
    assert "adcs restarted." in capsys.readouterr().out


def test_a_status_from_before_the_restart_is_not_its_answer(broker, monkeypatch, capsys):
    # host_status is retained, and it used to be read as the confirmation: the
    # command line said "restarted" before HOSTD had heard anything.
    broker.deliver(
        TOPICS["host_status"],
        {"profile": "GROUND", "errors": [], "units": {"cubesat@adcs.service": "active"}},
    )
    answer(broker, monkeypatch, "restart_service", "accepted", "asking HOSTD to restart adcs")
    assert cli.main(["restart", "adcs"]) == 1
    assert "No answer about adcs" in capsys.readouterr().err


def test_reboot_asks_once_and_waits_for_nothing(broker, capsys):
    # The answer would be the satellite going away, which this session is
    # about to experience directly.
    assert cli.main(["reboot"]) == 0
    published = broker.payloads(TOPICS["command"])
    assert [p["command"] for p in published] == ["reboot"]
    out = capsys.readouterr().out
    assert "Reboot requested" in out
    assert "GROUND" in out


def test_restart_of_an_unknown_service_needs_no_broker(capsys):
    assert cli.main(["restart", "telegram"]) == 2
    assert "Unknown service 'telegram'" in capsys.readouterr().err


def test_a_restart_hostd_complained_about_is_not_a_success(broker, monkeypatch, capsys):
    answer(broker, monkeypatch, "restart_service", "failed", "restart dhs: unit failed")
    assert cli.main(["restart", "dhs"]) == 1
    assert "unit failed" in capsys.readouterr().err


def test_a_restart_nobody_answered_names_the_logs(broker, capsys):
    assert cli.main(["restart", "comms"]) == 1
    assert "journalctl" in capsys.readouterr().err
