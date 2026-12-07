"""The allowlist is the reason a root service in this project is acceptable."""

import pytest

from cubesat.hostd.allowlist import (
    DASHBOARD_UNIT,
    DENIED_UNITS,
    HOSTD_OWNED,
    MDNS_UNIT,
    MISSION_UNITS,
    Allowlist,
    Refused,
    unit_for,
)


def test_the_four_mission_services_and_the_dashboard_are_permitted():
    # Exactly the units a profile can ask for. EPS and OBC are always-on and
    # outside profile control, so they are not here.
    allowlist = Allowlist()
    for service in ("adcs", "payload", "dhs", "comms"):
        assert allowlist.permits(unit_for(service))
    assert allowlist.permits(DASHBOARD_UNIT)
    assert not allowlist.permits(unit_for("eps"))


def test_the_permitted_set_is_a_constant_and_nothing_else():
    # Since 2026-12-04 nothing widens it: the Pi hosts nothing but the
    # satellite, and the external_units registry went with what it listed.
    assert Allowlist().permitted == MISSION_UNITS | {DASHBOARD_UNIT, MDNS_UNIT}


def test_a_unit_nobody_named_is_refused_without_a_process():
    # The whole point: a typo in a profile fails to start something, it does not
    # take down anything foreign.
    allowlist = Allowlist()
    assert not allowlist.permits("starmap.service")
    with pytest.raises(Refused, match="not on the allowlist"):
        allowlist.check("starmap.service")


@pytest.mark.parametrize("unit", sorted(DENIED_UNITS))
def test_the_denied_units_are_never_permitted(unit):
    allowlist = Allowlist()
    assert not allowlist.permits(unit)
    assert unit not in allowlist.permitted
    with pytest.raises(Refused):
        allowlist.check(unit)


@pytest.mark.parametrize("unit", ["ssh.service", "sshd.service"])
def test_ssh_is_denied_under_both_of_its_names(unit):
    # FLIGHT takes SSH away by taking the Wi-Fi down, never by stopping the
    # daemon: when the radio comes back, SSH must already be listening.
    assert unit in DENIED_UNITS
    with pytest.raises(Refused, match="sawing off the branch"):
        Allowlist().check(unit)


def test_network_manager_is_denied():
    # Every network mode goes through nmcli, so stopping it takes away the way
    # back to a reachable profile.
    assert not Allowlist().permits("NetworkManager.service")


def test_the_mdns_daemon_is_listed_here_although_no_profile_names_it():
    # This file is the whole inventory of what root can systemctl: a reader who
    # concluded from it that HOSTD never touches avahi would be wrong.
    allowlist = Allowlist()
    assert allowlist.permits(MDNS_UNIT)
    assert MDNS_UNIT in allowlist.permitted


def test_the_units_hostd_owns_are_not_units_a_profile_starts_and_stops():
    # Otherwise "stop everything this profile did not ask for" would take the
    # mDNS daemon down a step before the network module brings it back up.
    allowlist = Allowlist()
    assert allowlist.permitted >= HOSTD_OWNED
    assert not (HOSTD_OWNED & allowlist.profile_units)
    assert allowlist.profile_units == allowlist.permitted - HOSTD_OWNED


def test_the_denied_units_are_refused_with_the_reason_said_out_loud():
    with pytest.raises(Refused, match="sawing off the branch it sits on"):
        Allowlist().check("mosquitto.service")


def test_a_service_name_becomes_its_template_instance():
    assert unit_for("adcs") == "cubesat@adcs.service"
