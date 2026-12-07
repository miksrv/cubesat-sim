import textwrap
from dataclasses import fields

import pytest

from cubesat.common import profiles
from cubesat.common.profiles import DownlinkSpec
from cubesat.common.states import MissionMode, NetworkMode, Persistence, Profile


def write(tmp_path, body: str):
    path = tmp_path / "profiles.yaml"
    path.write_text(textwrap.dedent(body))
    return path


MINIMAL = """
    default_profile: MAINTENANCE
    profiles:
      MAINTENANCE:
        mission: standby
        network: { mode: client }
        services: []
        persistence: none
"""


# ── the real file in this repository ─────────────────────────────────────────


def test_repository_profiles_load():
    cfg = profiles.load()
    assert cfg.default is Profile.GROUND
    assert set(cfg.profiles) == set(Profile)


def test_there_are_exactly_three_profiles():
    # Decided 2026-12-04, when the Pi stopped hosting anything but the
    # satellite: somebody is looking at it, nobody is, or it is being serviced.
    assert {p.value for p in Profile} == {"GROUND", "FLIGHT", "MAINTENANCE"}


def test_flight_is_offline_records_and_expires():
    flight = profiles.load().get(Profile.FLIGHT)
    assert flight.network.mode is NetworkMode.OFF
    assert flight.records
    # FLIGHT kills Wi-Fi, so a TTL is the timed way back to a reachable host.
    assert flight.ttl_minutes and flight.ttl_minutes > 0


def test_ground_shows_the_satellite_and_records_nothing():
    ground = profiles.load().get(Profile.GROUND)
    assert set(ground.services) == {"adcs", "payload", "dhs", "comms"}
    assert ground.dashboard
    assert ground.persistence is Persistence.NONE
    assert not ground.records
    assert ground.mission is MissionMode.ACTIVE


def test_only_ground_offers_live_video():
    # It needs the dashboard, and the field and the bench have none.
    cfg = profiles.load()
    assert {name for name, spec in cfg.profiles.items() if spec.live_video} == {Profile.GROUND}


def test_ground_joins_a_network_and_falls_back_to_its_own():
    net = profiles.load().get(Profile.GROUND).network
    assert net.mode is NetworkMode.CLIENT
    assert net.fallback
    assert net.fallback_attempts == 2


def test_maintenance_keeps_ground_s_network_so_the_access_point_survives_it():
    # HOSTD leaves the radio alone when the network spec has not changed; a
    # different block here would take a fallback AP down under the person who
    # asked for MAINTENANCE.
    cfg = profiles.load()
    assert cfg.get(Profile.MAINTENANCE).network == cfg.get(Profile.GROUND).network


def test_lora_is_the_only_downlink_channel_a_profile_can_name():
    # The cloud API is gone: no ground station was ever deployed, and the ground
    # segment is now an interface over the satellite's own dashboard rather than
    # a service the satellite reports into. A profile naming a channel that does
    # not exist would be a promise nothing keeps.
    #
    # `beacon` is not a second channel — it is the starting state of the one
    # channel there is, which is why it lives in this block rather than beside
    # it.
    assert {f.name for f in fields(DownlinkSpec)} == {"lora", "beacon"}


def test_the_desk_profile_listens_without_beaconing():
    # Decided 2026-09-01. On the desk the satellite is a metre from its
    # operator with the dashboard open, so beaconing at them over a shared mesh
    # channel is noise — while still *hearing* an uplinked command is what
    # makes the radio worth having there at all. Quiet, not deaf.
    ground = profiles.load().get(Profile.GROUND)
    assert ground.downlink.lora is True
    assert ground.downlink.beacon is False


def test_flight_beacons():
    # FLIGHT is the case the beacon exists for: Wi-Fi is down and the beacon is
    # the only thing saying the satellite is still alive.
    assert profiles.load().get(Profile.FLIGHT).downlink.beacon is True


def test_exactly_one_profile_is_deaf_on_lora():
    # MAINTENANCE frees the serial port for reflashing the Heltec, and that is
    # the only reason a profile may be deaf: everywhere else the radio listens,
    # so a satellite is reachable over LoRa without SSH — including from SAFE,
    # which FLIGHT can descend into with no other way in.
    cfg = profiles.load()
    deaf = {p for p in Profile if not cfg.get(p).downlink.lora}
    assert deaf == {Profile.MAINTENANCE}


# ── loading and validation ───────────────────────────────────────────────────


def test_minimal_profile_gets_documented_defaults(tmp_path):
    cfg = profiles.load(write(tmp_path, MINIMAL))
    spec = cfg.get(Profile.MAINTENANCE)
    assert spec.mission is MissionMode.STANDBY
    assert spec.power.governor == "ondemand"
    assert spec.power.cadence_scale == 1.0
    assert spec.downlink.lora is False
    assert spec.ttl_minutes is None
    assert spec.dashboard is False
    assert spec.network.fallback is None
    assert spec.network.fallback_attempts == 2
    assert spec.live_video is False


def test_default_profile_defaults_to_ground(tmp_path):
    body = MINIMAL.replace("default_profile: MAINTENANCE", "").replace(
        "      MAINTENANCE:", "      GROUND:"
    )
    assert profiles.load(write(tmp_path, body)).default is Profile.GROUND


def test_missing_file_is_an_error(tmp_path):
    with pytest.raises(profiles.ProfileError, match="not found"):
        profiles.load(tmp_path / "absent.yaml")


def test_empty_file_is_an_error(tmp_path):
    with pytest.raises(profiles.ProfileError, match="no profiles"):
        profiles.load(write(tmp_path, "profiles: {}\n"))


def test_unknown_profile_name_is_rejected(tmp_path):
    with pytest.raises(profiles.ProfileError, match="unknown profile name"):
        profiles.load(write(tmp_path, MINIMAL + "      ORBIT:\n        mission: standby\n"))


def test_missing_required_key_is_named(tmp_path):
    body = """
        profiles:
          MAINTENANCE:
            mission: standby
            network: { mode: client }
    """
    with pytest.raises(profiles.ProfileError, match="missing required key 'services'"):
        profiles.load(write(tmp_path, body))


def test_bad_network_mode_is_rejected(tmp_path):
    with pytest.raises(profiles.ProfileError, match="bad network mode"):
        profiles.load(write(tmp_path, MINIMAL.replace("mode: client", "mode: carrier-pigeon")))


def test_access_point_without_a_connection_is_rejected(tmp_path):
    # An AP with nothing to raise would leave the satellite unreachable, which
    # is the one thing an access point cannot afford.
    with pytest.raises(profiles.ProfileError, match="requires a connection"):
        profiles.load(write(tmp_path, MINIMAL.replace("mode: client", "mode: ap")))


def test_external_units_at_the_top_level_is_refused(tmp_path):
    # Removed 2026-12-04 with everything the Pi used to host. Refused rather
    # than ignored: a registry that parses and does nothing reads as a lever.
    body = MINIMAL + "    external_units:\n      - unit: starmap.service\n"
    with pytest.raises(profiles.ProfileError, match="external_units is no longer supported"):
        profiles.load(write(tmp_path, body))


def test_external_units_inside_a_profile_is_refused(tmp_path):
    body = MINIMAL.replace("services: []", "services: []\n        external_units: start")
    with pytest.raises(profiles.ProfileError, match="external_units is no longer supported"):
        profiles.load(write(tmp_path, body))


FALLBACK = MINIMAL.replace(
    "network: { mode: client }",
    "network: { mode: client, fallback: cubesat-ap, fallback_attempts: 3 }",
)


def test_a_client_may_fall_back_to_an_access_point(tmp_path):
    net = profiles.load(write(tmp_path, FALLBACK)).get(Profile.MAINTENANCE).network
    assert net.fallback == "cubesat-ap"
    assert net.fallback_attempts == 3


@pytest.mark.parametrize("mode", ["ap, connection: cubesat-ap", '"off"'])
def test_a_fallback_is_only_for_a_client(tmp_path, mode):
    body = FALLBACK.replace("mode: client", f"mode: {mode}")
    with pytest.raises(profiles.ProfileError, match="applies only to mode 'client'"):
        profiles.load(write(tmp_path, body))


@pytest.mark.parametrize("value", ['""', "42", "[a, b]"])
def test_a_fallback_must_name_a_connection(tmp_path, value):
    body = FALLBACK.replace("fallback: cubesat-ap", f"fallback: {value}")
    with pytest.raises(profiles.ProfileError, match="must name a connection"):
        profiles.load(write(tmp_path, body))


@pytest.mark.parametrize("value", ["true", "soon", "[1]", "1.5"])
def test_fallback_attempts_must_be_a_whole_number(tmp_path, value):
    body = FALLBACK.replace("fallback_attempts: 3", f"fallback_attempts: {value}")
    with pytest.raises(profiles.ProfileError, match="fallback_attempts must be a whole number"):
        profiles.load(write(tmp_path, body))


@pytest.mark.parametrize("value", ["0", "-5"])
def test_fallback_attempts_must_be_at_least_one(tmp_path, value):
    body = FALLBACK.replace("fallback_attempts: 3", f"fallback_attempts: {value}")
    with pytest.raises(profiles.ProfileError, match="fallback_attempts must be at least 1"):
        profiles.load(write(tmp_path, body))


def test_the_retired_fallback_wait_is_refused(tmp_path):
    body = FALLBACK.replace("fallback_attempts: 3", "fallback_after_sec: 60")
    with pytest.raises(profiles.ProfileError, match="replaced by fallback_attempts"):
        profiles.load(write(tmp_path, body))


def test_unknown_service_is_rejected(tmp_path):
    # HOSTD refuses to touch units outside the allowlist, so a profile naming a
    # service that does not exist must fail loudly at load instead.
    with pytest.raises(profiles.ProfileError, match=r"unknown services \['telemetry'\]"):
        profiles.load(write(tmp_path, MINIMAL.replace("services: []", "services: [telemetry]")))


def test_unknown_governor_is_rejected(tmp_path):
    body = MINIMAL + "        power: { governor: turbo }\n"
    with pytest.raises(profiles.ProfileError, match="unknown CPU governor"):
        profiles.load(write(tmp_path, body))


def test_non_positive_cadence_scale_is_rejected(tmp_path):
    body = MINIMAL + "        power: { cadence_scale: 0 }\n"
    with pytest.raises(profiles.ProfileError, match="cadence_scale must be positive"):
        profiles.load(write(tmp_path, body))


def test_non_positive_ttl_is_rejected(tmp_path):
    body = MINIMAL + "        ttl_minutes: 0\n"
    with pytest.raises(profiles.ProfileError, match="ttl_minutes must be positive"):
        profiles.load(write(tmp_path, body))


def test_bad_mission_mode_is_rejected(tmp_path):
    with pytest.raises(profiles.ProfileError, match="not a valid MissionMode"):
        profiles.load(write(tmp_path, MINIMAL.replace("mission: standby", "mission: cruising")))


def test_persistence_without_an_active_mission_is_rejected(tmp_path):
    # Otherwise the profile promises a recording that nothing will ever produce.
    with pytest.raises(profiles.ProfileError, match="persistence requires mission 'active'"):
        body = MINIMAL.replace("persistence: none", "persistence: mission_db")
        profiles.load(write(tmp_path, body))


def test_default_profile_must_be_defined(tmp_path):
    with pytest.raises(profiles.ProfileError, match="is not defined"):
        body = MINIMAL.replace("default_profile: MAINTENANCE", "default_profile: FLIGHT")
        profiles.load(write(tmp_path, body))


def test_bad_default_profile_name_is_rejected(tmp_path):
    with pytest.raises(profiles.ProfileError, match="bad default_profile"):
        body = MINIMAL.replace("default_profile: MAINTENANCE", "default_profile: LUNAR")
        profiles.load(write(tmp_path, body))


def test_getting_an_undefined_profile_is_an_error(tmp_path):
    cfg = profiles.load(write(tmp_path, MINIMAL))
    with pytest.raises(profiles.ProfileError, match="not defined"):
        cfg.get(Profile.FLIGHT)


def test_getting_a_nonsense_profile_is_an_error(tmp_path):
    cfg = profiles.load(write(tmp_path, MINIMAL))
    with pytest.raises(profiles.ProfileError, match="unknown profile"):
        cfg.get("ORBITING")


def test_live_video_must_be_a_boolean(tmp_path):
    body = MINIMAL.replace("persistence: none", "persistence: none\n        live_video: sometimes")
    with pytest.raises(profiles.ProfileError, match="live_video must be true or false"):
        profiles.load(write(tmp_path, body))


def test_live_video_needs_a_dashboard_to_be_seen_through(tmp_path):
    body = MINIMAL.replace("persistence: none", "persistence: none\n        live_video: true")
    with pytest.raises(profiles.ProfileError, match="requires dashboard"):
        profiles.load(write(tmp_path, body))


def test_live_video_with_a_dashboard_loads(tmp_path):
    body = MINIMAL.replace(
        "persistence: none", "persistence: none\n        dashboard: true\n        live_video: true"
    )
    assert profiles.load(write(tmp_path, body)).get(Profile.MAINTENANCE).live_video is True
