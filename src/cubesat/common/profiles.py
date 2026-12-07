"""Loading and validating ``config/profiles.yaml``.

Profiles are data, not code: adding one must not require editing OBC. That only
holds if the loader validates hard, so a malformed profile fails at load with a
clear message instead of half-applying at 2 a.m. in a backpack.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from cubesat.common import config
from cubesat.common.states import MissionMode, NetworkMode, Persistence, Profile

#: Mission services a profile may ask for. Not a free-form list: OBC and EPS are
#: always-on and outside profile control, and HOSTD refuses anything else.
KNOWN_SERVICES = frozenset({"adcs", "payload", "dhs", "comms"})

VALID_GOVERNORS = frozenset({"ondemand", "powersave", "performance", "conservative"})


class ProfileError(ValueError):
    """A profile definition is malformed or names something unknown."""


@dataclass(frozen=True)
class NetworkSpec:
    mode: NetworkMode
    #: The NetworkManager connection to raise for ``mode: ap``, by name.
    #:
    #: A name rather than an SSID and a password (2026-09-04). The SSID, the
    #: pre-shared key, the address plan and the band belong to one connection
    #: profile that ``scripts/install.sh`` creates once, and NetworkManager keeps
    #: it in ``/etc/NetworkManager/system-connections/`` at 0600, root-only —
    #: which is where a Wi-Fi password may live and ``profiles.yaml``, committed
    #: to git, is not. It also makes the AP's address knowable *before* leaving
    #: the house: ``nmcli device wifi hotspot`` picked both the address and a
    #: random key by itself, so an operator standing in front of an access point
    #: could not join it without first getting a shell on the satellite — which
    #: is the one thing the access point exists to avoid needing.
    connection: str | None = None
    advertise_mdns: bool = False
    #: In ``mode: client``, the access point to raise when no saved network
    #: could be joined in ``fallback_attempts`` rounds (2026-12-04).
    #:
    #: The case is the satellite carried somewhere new: switched on at a
    #: school, a park, a friend's house, where none of the networks
    #: NetworkManager remembers is in range. Without a fallback it would sit
    #: there with a dashboard nobody can reach; with one it becomes its own
    #: network, and the address on the sticker works. It is the same named
    #: connection ``mode: ap`` raises, so the SSID and the key are still the
    #: ones ``scripts/install.sh`` stored root-only.
    #:
    #: **Decided once per apply, never revisited.** HOSTD does not drop the
    #: access point to look for the home network again: one Wi-Fi radio cannot
    #: scan while it is an AP without knocking the phones off it, and a home
    #: router that reboots must not be able to turn a satellite on the LAN into
    #: an access point somebody then has to go and find. Applying the profile
    #: again — or rebooting — is the retry.
    fallback: str | None = None
    #: How many times every saved network is tried, by name, before the
    #: fallback is raised (2026-12-06). Replaced ``fallback_after_sec``, a
    #: passive wait on NetworkManager's own autoconnect.
    fallback_attempts: int = 2


@dataclass(frozen=True)
class PowerSpec:
    governor: str = "ondemand"
    #: Multiplies every poll interval. Below 1 polls faster.
    cadence_scale: float = 1.0


@dataclass(frozen=True)
class DownlinkSpec:
    """Which outbound channels a profile permits, and how it starts out.

    It stays a block rather than a bare ``lora`` flag on the profile: there was a
    cloud API here until the ground segment was rebuilt as an interface over the
    satellite's own dashboard, and a second channel is a plausible thing to want
    again.

    ``lora`` and ``beacon`` are two different statements, and conflating them is
    the mistake this pair exists to prevent:

    * ``lora`` is the **envelope** — whether the radio is part of the mission at
      all. False means the inbox is not even polled, and no ground command can
      widen it.
    * ``beacon`` is the **starting state of transmission inside that envelope**,
      applied on entering the profile. False means the satellite listens but says
      nothing until somebody asks it to — over the radio, over SSH, or from the
      dashboard, all of which end at the same ``set_comms_config``.

    Added 2026-09-01 for the desk case: in ``GROUND`` the satellite is
    a metre from its operator and beaconing at them over a shared mesh channel is
    noise, while still hearing an uplinked ``set_profile`` is exactly what makes
    the radio worth having there.
    """

    lora: bool = False
    beacon: bool = True


@dataclass(frozen=True)
class ProfileSpec:
    name: Profile
    mission: MissionMode
    network: NetworkSpec
    services: tuple[str, ...]
    dashboard: bool
    persistence: Persistence
    downlink: DownlinkSpec
    power: PowerSpec
    ttl_minutes: int | None = None
    #: Whether PAYLOAD may stream the camera to the dashboard (2026-12-06).
    #: Its own key rather than implied by ``dashboard``: a viewer is not a
    #: camera, and a profile that serves a page should not thereby run the
    #: sensor and the encoder for anybody who opens it.
    live_video: bool = False

    @property
    def records(self) -> bool:
        """Whether this profile permits writing telemetry at all.

        Persistence is a property of the profile; how *often* rows are written
        is a property of the mission state. The pre-rewrite code gated writes on
        a SCIENCE state entered by ground command, which meant FLIGHT recorded
        nothing unless someone remembered to send that command before leaving
        the house. The gate went first, and the state itself followed once it
        was clear nothing else had ever depended on it.
        """
        return self.persistence is not Persistence.NONE


@dataclass(frozen=True)
class ProfileConfig:
    default: Profile
    profiles: dict[Profile, ProfileSpec]

    def get(self, name: Profile | str) -> ProfileSpec:
        try:
            key = Profile(name)
        except ValueError as exc:
            raise ProfileError(f"unknown profile {name!r}") from exc
        if key not in self.profiles:
            raise ProfileError(f"profile {key.value} is not defined in profiles.yaml")
        return self.profiles[key]


def _attempts(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProfileError(f"profile {name}: fallback_attempts must be a whole number")
    return value


def _spec(name: str, raw: dict[str, Any]) -> ProfileSpec:
    try:
        profile = Profile(name)
    except ValueError as exc:
        raise ProfileError(f"unknown profile name {name!r} in profiles.yaml") from exc

    def need(key: str) -> Any:
        if key not in raw:
            raise ProfileError(f"profile {name}: missing required key {key!r}")
        return raw[key]

    net_raw = need("network")
    # Parsed outside the try below: ProfileError is a ValueError, and inside it
    # this message would be relabelled as a bad network mode.
    if "fallback_after_sec" in net_raw:
        # Refused rather than ignored: a wait that no longer happens would read
        # as a knob that still works.
        raise ProfileError(f"profile {name}: fallback_after_sec is replaced by fallback_attempts")
    fallback_attempts = _attempts(name, net_raw.get("fallback_attempts", 2))
    try:
        network = NetworkSpec(
            mode=NetworkMode(net_raw.get("mode", "off")),
            connection=net_raw.get("connection"),
            advertise_mdns=bool(net_raw.get("advertise_mdns", False)),
            fallback=net_raw.get("fallback"),
            fallback_attempts=fallback_attempts,
        )
    except ValueError as exc:
        raise ProfileError(f"profile {name}: bad network mode {net_raw.get('mode')!r}") from exc

    if network.mode is NetworkMode.AP and not network.connection:
        raise ProfileError(f"profile {name}: network mode 'ap' requires a connection")
    if network.fallback is not None:
        # Only a client can fail to find a network; an AP or a silent radio has
        # nothing to fall back from, and a key that does nothing is a key
        # somebody later believes in.
        if network.mode is not NetworkMode.CLIENT:
            raise ProfileError(f"profile {name}: network fallback applies only to mode 'client'")
        if not isinstance(network.fallback, str) or not network.fallback:
            raise ProfileError(f"profile {name}: network fallback must name a connection")
    if network.fallback_attempts < 1:
        raise ProfileError(f"profile {name}: fallback_attempts must be at least 1")

    services = tuple(need("services"))
    unknown = set(services) - KNOWN_SERVICES
    if unknown:
        raise ProfileError(f"profile {name}: unknown services {sorted(unknown)}")

    try:
        mission = MissionMode(need("mission"))
        persistence = Persistence(need("persistence"))
    except ValueError as exc:
        raise ProfileError(f"profile {name}: {exc}") from exc

    power_raw = raw.get("power", {})
    governor = power_raw.get("governor", "ondemand")
    if governor not in VALID_GOVERNORS:
        raise ProfileError(f"profile {name}: unknown CPU governor {governor!r}")
    scale = float(power_raw.get("cadence_scale", 1.0))
    if scale <= 0:
        raise ProfileError(f"profile {name}: cadence_scale must be positive")

    down_raw = raw.get("downlink", {})
    ttl = raw.get("ttl_minutes")
    if ttl is not None:
        ttl = int(ttl)
        if ttl <= 0:
            raise ProfileError(f"profile {name}: ttl_minutes must be positive or null")

    live_video = raw.get("live_video", False)
    if not isinstance(live_video, bool):
        raise ProfileError(f"profile {name}: live_video must be true or false")
    dashboard = bool(raw.get("dashboard", False))
    if live_video and not dashboard:
        # Nothing would serve it: the stream reaches a browser only through
        # DASHBOARD, and a lever with nothing on the other end is a lie.
        raise ProfileError(f"profile {name}: live_video requires dashboard: true")

    # A profile that runs no mission cannot meaningfully record or serve a
    # dashboard; catching it here beats debugging an empty database later.
    if mission is not MissionMode.ACTIVE and persistence is not Persistence.NONE:
        raise ProfileError(f"profile {name}: persistence requires mission 'active'")

    return ProfileSpec(
        name=profile,
        mission=mission,
        network=network,
        services=services,
        dashboard=dashboard,
        persistence=persistence,
        downlink=DownlinkSpec(
            lora=bool(down_raw.get("lora", False)),
            # Defaults true: a profile that permits the radio and says nothing
            # about the beacon means "transmit as the beacon table allows",
            # which is what every profile meant before this field existed.
            beacon=bool(down_raw.get("beacon", True)),
        ),
        power=PowerSpec(governor=governor, cadence_scale=scale),
        ttl_minutes=ttl,
        live_video=live_video,
    )


def load(path: Path | None = None) -> ProfileConfig:
    """Load and validate the profile configuration."""
    target = path or config.PROFILES_FILE
    if not target.exists():
        raise ProfileError(f"profiles file not found: {target}")
    with target.open() as fh:
        raw = yaml.safe_load(fh) or {}

    profiles_raw = raw.get("profiles") or {}
    if not profiles_raw:
        raise ProfileError(f"{target}: no profiles defined")

    if "external_units" in raw:
        # Removed on 2026-12-04 together with everything the Pi used to host
        # beside the satellite. Refused rather than ignored: a registry that
        # parses and does nothing would read as a lever that still works.
        raise ProfileError(
            f"{target}: external_units is no longer supported — the satellite hosts "
            "nothing but itself"
        )

    profiles = {}
    for name, body in profiles_raw.items():
        if isinstance(body, dict) and "external_units" in body:
            raise ProfileError(f"profile {name}: external_units is no longer supported")
        spec = _spec(name, body or {})
        profiles[spec.name] = spec

    try:
        default = Profile(raw.get("default_profile", Profile.GROUND.value))
    except ValueError as exc:
        raise ProfileError(f"{target}: bad default_profile") from exc
    if default not in profiles:
        raise ProfileError(f"{target}: default_profile {default.value} is not defined")

    return ProfileConfig(default=default, profiles=profiles)
