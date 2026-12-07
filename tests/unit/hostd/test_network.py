"""Bringing up an access point is the fiddliest thing in this project.

Which is why it is its own module: testable apart from unit management, and
reporting failures rather than raising them — a profile whose services started
but whose AP never came up is a real state, and the one OBC most needs to see.
"""

from __future__ import annotations

from cubesat.common.profiles import NetworkSpec
from cubesat.common.states import NetworkMode
from cubesat.hostd.allowlist import MDNS_UNIT, Allowlist, Refused
from cubesat.hostd.executor import RecordingExecutor
from cubesat.hostd.network import (
    DEFAULT_AP_CONNECTION,
    LEGACY_HOTSPOT_CONNECTION,
    UNKNOWN_MODE,
    Network,
    NetworkState,
)
from tests.unit.hostd.test_executor import ScriptedExecutor

TWO_STATIONS = """Station aa:bb:cc:dd:ee:ff (on wlan0)
\tinactive time:\t100 ms
Station 11:22:33:44:55:66 (on wlan0)
\tinactive time:\t8 ms
"""

#: The connection an AP profile names, and what NetworkManager answers when
#: asked what it broadcasts. The two are separate on purpose: the connection is
#: what HOSTD raises, the SSID is what a visitor types into a phone, and reading
#: the second out of the first is what keeps host_status describing the radio
#: rather than a YAML file.
AP_CONNECTION = "cubesat-ap"
SSID_QUERY = ("nmcli", "-g", "802-11-wireless.ssid", "connection", "show")


class PermitsNothing:
    """An allowlist that refuses everything.

    Defence in depth: a real ``Allowlist`` always permits the mDNS unit, so the
    only way to exercise the refusal path is to hand the module one that does
    not — which is what a future edit to the allowlist would look like.
    """

    def check(self, unit):
        raise Refused(f"{unit} is not on the allowlist")


def build(allowlist=None, **kwargs):
    executor = ScriptedExecutor(**kwargs)
    return Network(executor, allowlist or Allowlist()), executor


def test_client_mode_turns_the_radio_on_and_lets_networkmanager_reconnect():
    # The home network's credentials are not in profiles.yaml and must not be:
    # NetworkManager already has them and autoconnects once the access point's
    # connection is out of the way.
    network, executor = build()
    state = network.apply(NetworkSpec(mode=NetworkMode.CLIENT))

    assert state == NetworkState(mode="client", ssid=None, clients=None, errors=())
    assert ("nmcli", "radio", "wifi", "on") in executor.calls
    assert ("nmcli", "connection", "down", DEFAULT_AP_CONNECTION) in executor.calls


def test_leaving_ap_mode_also_takes_down_the_connection_the_old_code_created():
    # A satellite upgraded while an `nmcli device wifi hotspot` AP was up still
    # has that connection running, and nothing else would ever take it down.
    network, executor = build()
    network.apply(NetworkSpec(mode=NetworkMode.CLIENT))
    assert ("nmcli", "connection", "down", LEGACY_HOTSPOT_CONNECTION) in executor.calls


def test_leaving_ap_mode_takes_down_the_connection_that_was_actually_raised():
    # Not the installed default: a profile may name its own, and taking down a
    # name that was never up would leave the real access point broadcasting
    # while host_status claimed client mode.
    network, executor = build(outputs={("iw",): TWO_STATIONS})
    network.apply(NetworkSpec(mode=NetworkMode.AP, connection="expo-ap"))
    executor.calls.clear()
    network.apply(NetworkSpec(mode=NetworkMode.CLIENT))
    assert ("nmcli", "connection", "down", "expo-ap") in executor.calls


def test_no_access_point_to_take_down_is_the_ordinary_case_and_not_an_error():
    # Switching from one client profile to another. Errors on host_status have
    # to mean something.
    network, _ = build(fails=[("nmcli", "connection", "down")])
    assert network.apply(NetworkSpec(mode=NetworkMode.CLIENT)).errors == ()


def test_ap_mode_raises_the_named_connection_and_reports_what_it_broadcasts():
    network, executor = build(
        outputs={("iw",): TWO_STATIONS, SSID_QUERY: "cubesat\n"},
    )
    state = network.apply(
        NetworkSpec(mode=NetworkMode.AP, connection=AP_CONNECTION, advertise_mdns=True)
    )

    assert state.mode == "ap"
    # Read back out of NetworkManager rather than echoed from the profile:
    # profiles.yaml names a connection and carries no SSID at all, so this is
    # what is actually being broadcast.
    assert state.ssid == "cubesat"
    assert state.clients == 2
    assert state.errors == ()
    assert ("nmcli", "connection", "up", AP_CONNECTION, "ifname", "wlan0") in executor.calls
    assert ("systemctl", "start", MDNS_UNIT) in executor.calls


def test_an_access_point_whose_ssid_cannot_be_read_reports_a_null_one():
    # A connection that exists and came up, on a NetworkManager that will not
    # answer the query. The AP is genuinely up, so the mode is "ap"; the name is
    # withheld rather than guessed from the connection's own name, which is not
    # the same string and need not resemble it.
    network, _ = build(outputs={("iw",): TWO_STATIONS}, fails=[SSID_QUERY])
    state = network.apply(NetworkSpec(mode=NetworkMode.AP, connection=AP_CONNECTION))
    assert state.mode == "ap"
    assert state.ssid is None
    assert state.errors == ()


def test_an_empty_ssid_reads_as_absent_rather_than_as_an_empty_name():
    network, _ = build(outputs={("iw",): TWO_STATIONS, SSID_QUERY: "\n"})
    state = network.apply(NetworkSpec(mode=NetworkMode.AP, connection=AP_CONNECTION))
    assert state.ssid is None


def test_an_access_point_with_no_connection_name_is_refused_before_nmcli_is_called():
    # profiles.py refuses this at load; this is the second half of the same
    # guarantee, at the point where the value would reach a command line.
    network, executor = build()
    state = network.apply(NetworkSpec(mode=NetworkMode.AP, connection=None))

    assert state.mode == UNKNOWN_MODE
    assert "without a connection name" in state.errors[0]
    assert not any(call[:3] == ("nmcli", "connection", "up") for call in executor.calls)


def test_off_means_the_radio_is_down():
    network, executor = build()
    state = network.apply(NetworkSpec(mode=NetworkMode.OFF))
    assert state.mode == "off"
    assert ("nmcli", "radio", "wifi", "off") in executor.calls
    # FLIGHT has no dashboard to advertise, and nothing to advertise it on.
    assert ("systemctl", "stop", MDNS_UNIT) in executor.calls


def test_a_radio_that_will_not_come_up_is_reported_not_raised():
    network, executor = build(fails=[("nmcli", "radio")])
    state = network.apply(NetworkSpec(mode=NetworkMode.AP, connection=AP_CONNECTION))

    assert state.mode == UNKNOWN_MODE
    assert state.errors and "radio wifi on" in state.errors[0]
    # And the access point was not attempted on a radio that is not on.
    assert not any(call[:3] == ("nmcli", "connection", "up") for call in executor.calls)


def test_an_access_point_that_does_not_come_up_leaves_the_mode_unknown():
    # Not "ap": host_status is the one topic that exists to be believed. The
    # likeliest cause in the field is a satellite upgraded by `git pull` alone,
    # whose NetworkManager has never heard of the connection install.sh creates.
    network, _ = build(fails=[("nmcli", "connection", "up")])
    state = network.apply(NetworkSpec(mode=NetworkMode.AP, connection=AP_CONNECTION))
    assert state.mode == UNKNOWN_MODE
    assert state.clients is None
    assert state.ssid is None
    assert AP_CONNECTION in state.errors[0]


def test_mdns_that_will_not_start_is_an_error_but_not_a_wrong_mode():
    # The radio is exactly where it was asked to be; avahi is missing.
    network, _ = build(fails=[("systemctl", "start", MDNS_UNIT)])
    state = network.apply(NetworkSpec(mode=NetworkMode.CLIENT, advertise_mdns=True))
    assert state.mode == "client"
    assert MDNS_UNIT in state.errors[0]


def test_failing_to_stop_an_mdns_daemon_that_is_not_installed_is_not_an_error():
    # Otherwise every profile on an image without avahi — including the default
    # one applied at every boot — would report itself partially applied.
    network, _ = build(fails=[("systemctl", "stop", MDNS_UNIT)])
    assert network.apply(NetworkSpec(mode=NetworkMode.CLIENT)).errors == ()


def test_the_client_count_is_null_rather_than_a_guessed_zero():
    # "0 visitors" that actually means "we cannot tell" is worse than nothing.
    network, _ = build(fails=[("iw",)])
    assert network.client_count() is None


def test_the_client_count_reads_the_stations_iw_reports():
    network, _ = build(outputs={("iw",): TWO_STATIONS})
    assert network.client_count() == 2
    assert Network(RecordingExecutor(), Allowlist()).client_count() == 0


def test_the_mdns_unit_is_checked_against_the_allowlist_like_any_other():
    # Same check, same words, before the argv exists — the allowlist is the one
    # place that says what root may systemctl, avahi included.
    network, executor = build(allowlist=PermitsNothing())
    state = network.apply(NetworkSpec(mode=NetworkMode.CLIENT, advertise_mdns=True))
    assert not any(MDNS_UNIT in call for call in executor.calls)
    assert "not on the allowlist" in state.errors[0]
    # And the mode is still what was asked for: this is not a radio failure.
    assert state.mode == "client"


def test_a_refused_mdns_stop_is_as_quiet_as_a_failed_one():
    network, _ = build(allowlist=PermitsNothing())
    assert network.apply(NetworkSpec(mode=NetworkMode.CLIENT)).errors == ()


def test_the_published_network_object_is_the_five_documented_fields():
    state = NetworkState(
        mode="ap", ssid="cubesat", clients=2, errors=("x",), fallback=True, address="192.168.66.1"
    )
    assert state.as_dict() == {
        "mode": "ap",
        "ssid": "cubesat",
        "clients": 2,
        "fallback": True,
        "address": "192.168.66.1",
    }


# ── a client that falls back to being the network ───────────────────────────

STATE_QUERY = ("nmcli", "-g", "GENERAL.STATE", "device", "show")
LIST_QUERY = ("nmcli", "-t", "-f", "NAME,TYPE", "connection", "show")
MODE_QUERY = ("nmcli", "-g", "802-11-wireless.mode", "connection", "show")
FALLBACK = NetworkSpec(mode=NetworkMode.CLIENT, fallback=AP_CONNECTION, fallback_attempts=2)
SAVED = (
    "home:802-11-wireless\n"
    "lo:loopback\n"
    "work\\:guest:802-11-wireless\n"
    "eth0:802-3-ethernet\n"
    f"{AP_CONNECTION}:802-11-wireless\n"
    "Hotspot:802-11-wireless\n"
)


def join_call(name):
    return ("nmcli", "--wait", "30", "connection", "up", name, "ifname", "wlan0")


def joins(executor):
    return [call[5] for call in executor.calls if call[:3] == ("nmcli", "--wait", "30")]


def raised_ap(executor) -> bool:
    return any(call[:3] == ("nmcli", "connection", "up") for call in executor.calls)


class Joinable(ScriptedExecutor):
    """NetworkManager on a site where only ``reachable`` is in range.

    The device reads connected only after a successful ``connection up``, and
    each saved connection answers with its own mode.
    """

    def __init__(self, *, reachable=(), listing=SAVED, modes=None, **kwargs):
        super().__init__(**kwargs)
        self.reachable = set(reachable)
        self.listing = listing
        self.modes = modes or {}
        self.connected = False

    def run(self, argv, *, timeout=0):
        from cubesat.hostd.executor import Result

        command = tuple(str(part) for part in argv)
        if command[:5] == STATE_QUERY:
            self.calls.append(command)
            state = "100 (connected)" if self.connected else "30 (disconnected)"
            return Result(command, 0, state + "\n")
        if command == LIST_QUERY and self.listing is not None:
            self.calls.append(command)
            return Result(command, 0, self.listing)
        if command[:5] == MODE_QUERY:
            self.calls.append(command)
            return Result(command, 0, self.modes.get(command[5], "infrastructure") + "\n")
        if command[:3] == ("nmcli", "--wait", "30"):
            self.calls.append(command)
            if command[5] in self.reachable:
                self.connected = True
                return Result(command, 0, "")
            return Result(command, 4, "", "The Wi-Fi network could not be found")
        return super().run(argv, timeout=timeout)


def test_a_client_already_on_a_network_never_raises_its_access_point():
    executor = Joinable()
    executor.connected = True
    state = Network(executor, Allowlist()).apply(FALLBACK)

    assert state.mode == "client"
    assert state.fallback is False
    assert not raised_ap(executor)
    # Asked once, answered at once: no saved network is touched.
    assert joins(executor) == []


def test_saved_networks_are_tried_by_name_until_one_joins(caplog):
    executor = Joinable(reachable={"work:guest"})
    with caplog.at_level("INFO"):
        state = Network(executor, Allowlist()).apply(FALLBACK)

    assert state.mode == "client"
    assert not raised_ap(executor)
    # Home first, then work; the colon in a name survives nmcli's escaping.
    assert joins(executor) == ["home", "work:guest"]
    assert "could not join 'home'" in caplog.text
    assert "joined 'work:guest'" in caplog.text


def test_every_saved_network_is_tried_twice_before_the_access_point(caplog):
    executor = Joinable(outputs={SSID_QUERY: "CubeSat\n", ("iw",): TWO_STATIONS})
    with caplog.at_level("WARNING"):
        state = Network(executor, Allowlist()).apply(FALLBACK)

    assert joins(executor) == ["home", "work:guest", "home", "work:guest"]
    assert state.mode == "ap"
    assert state.fallback is True
    assert state.ssid == "CubeSat"
    assert state.clients == 2
    assert state.errors == ()
    assert ("nmcli", "connection", "up", AP_CONNECTION, "ifname", "wlan0") in executor.calls
    assert "raising access point" in caplog.text


def test_the_number_of_rounds_comes_from_the_profile():
    executor = Joinable(outputs={SSID_QUERY: "CubeSat\n", ("iw",): ""})
    spec = NetworkSpec(mode=NetworkMode.CLIENT, fallback=AP_CONNECTION, fallback_attempts=1)
    Network(executor, Allowlist()).apply(spec)
    assert joins(executor) == ["home", "work:guest"]


def test_an_access_point_connection_is_never_joined_as_a_network():
    executor = Joinable(
        listing="home:802-11-wireless\nparty:802-11-wireless\n",
        modes={"party": "ap"},
        outputs={SSID_QUERY: "CubeSat\n", ("iw",): ""},
    )
    Network(executor, Allowlist()).apply(FALLBACK)
    assert joins(executor) == ["home", "home"]


def test_a_connection_whose_mode_cannot_be_read_is_still_tried():
    executor = Joinable(
        listing="home:802-11-wireless\n",
        fails=[MODE_QUERY],
        outputs={SSID_QUERY: "CubeSat\n", ("iw",): ""},
    )
    Network(executor, Allowlist()).apply(FALLBACK)
    assert joins(executor) == ["home", "home"]


def test_no_saved_network_raises_the_access_point_at_once(caplog):
    executor = Joinable(listing="lo:loopback\n", outputs={SSID_QUERY: "CubeSat\n", ("iw",): ""})
    with caplog.at_level("WARNING"):
        state = Network(executor, Allowlist()).apply(FALLBACK)
    assert joins(executor) == []
    assert state.mode == "ap"
    assert "no saved Wi-Fi network" in caplog.text


def test_an_unreadable_connection_list_counts_as_no_saved_network(caplog):
    executor = Joinable(
        listing=None, fails=[LIST_QUERY], outputs={SSID_QUERY: "CubeSat\n", ("iw",): ""}
    )
    with caplog.at_level("ERROR"):
        state = Network(executor, Allowlist()).apply(FALLBACK)
    assert state.fallback is True
    assert "could not list saved connections" in caplog.text


def test_a_join_that_reports_success_without_connecting_does_not_count():
    class Liar(Joinable):
        def run(self, argv, *, timeout=0):
            result = super().run(argv, timeout=timeout)
            self.connected = False
            return result

    executor = Liar(
        reachable={"home"},
        listing="home:802-11-wireless\n",
        outputs={SSID_QUERY: "CubeSat\n", ("iw",): ""},
    )
    assert Network(executor, Allowlist()).apply(FALLBACK).fallback is True


def test_a_failed_state_query_counts_as_not_connected():
    network, executor = build(
        fails=[STATE_QUERY], outputs={LIST_QUERY: "", SSID_QUERY: "cubesat\n", ("iw",): ""}
    )
    assert network.apply(FALLBACK).mode == "ap"


def test_an_unreadable_state_counts_as_not_connected():
    network, _ = build(
        outputs={
            STATE_QUERY: "connected\n",
            LIST_QUERY: "",
            SSID_QUERY: "cubesat\n",
            ("iw",): "",
        }
    )
    assert network.apply(FALLBACK).fallback is True


def test_a_fallback_access_point_that_does_not_come_up_is_an_error():
    network, _ = build(
        outputs={STATE_QUERY: "30 (disconnected)\n", LIST_QUERY: ""},
        fails=[("nmcli", "connection", "up")],
    )
    state = network.apply(FALLBACK)

    assert state.mode == UNKNOWN_MODE
    assert state.fallback is True
    assert any("connection up" in error for error in state.errors)


def test_a_client_without_a_fallback_tries_nothing_itself():
    network, executor = build(outputs={STATE_QUERY: "30 (disconnected)\n"})
    state = network.apply(NetworkSpec(mode=NetworkMode.CLIENT))

    assert state.mode == "client"
    assert not any(call[:5] == STATE_QUERY for call in executor.calls)
    assert joins(executor) == []


def test_the_mock_host_reports_itself_connected():
    # Otherwise every apply of GROUND on a laptop would walk the saved
    # networks and raise a pretend access point.
    network = Network(RecordingExecutor(), Allowlist())
    assert network.apply(FALLBACK).mode == "client"


ADDRESS_QUERY = ("nmcli", "-g", "IP4.ADDRESS", "device", "show")
JOINED_QUERY = ("nmcli", "-g", "GENERAL.CONNECTION", "device", "show")


def test_a_client_reports_which_network_it_joined_and_its_address():
    # Until 2026-12-06 a client reported no SSID, so the page could not say
    # which of the known networks the satellite was on.
    network, _ = build(
        outputs={
            JOINED_QUERY: "netplan-wlan0-Home\\:5G\n",
            SSID_QUERY: "Home:5G\n",
            ADDRESS_QUERY: "10.10.0.62/24 | 10.10.0.99/24\n",
        }
    )
    state = network.apply(NetworkSpec(mode=NetworkMode.CLIENT))
    assert state.ssid == "Home:5G"
    assert state.address == "10.10.0.62"
    assert state.as_dict()["address"] == "10.10.0.62"


def test_an_access_point_reports_its_own_address():
    network, _ = build(
        outputs={("iw",): TWO_STATIONS, SSID_QUERY: "CubeSat\n", ADDRESS_QUERY: "192.168.66.1/24\n"}
    )
    state = network.apply(NetworkSpec(mode=NetworkMode.AP, connection=AP_CONNECTION))
    assert state.address == "192.168.66.1"


def test_an_address_that_cannot_be_read_is_withheld():
    network, _ = build(fails=[ADDRESS_QUERY, JOINED_QUERY])
    state = network.apply(NetworkSpec(mode=NetworkMode.CLIENT))
    assert state.address is None
    assert state.ssid is None


def test_a_radio_that_is_off_has_no_address_to_report():
    network, executor = build(outputs={ADDRESS_QUERY: "10.10.0.62/24\n"})
    state = network.apply(NetworkSpec(mode=NetworkMode.OFF))
    assert state.address is None
    assert ADDRESS_QUERY not in [tuple(call[:5]) for call in executor.calls]
