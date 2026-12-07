"""The validator behind the wire contract.

The contract itself is exercised by the whole suite — every payload any
service publishes is checked against it (``tests/conftest.py``). What is tested
here is that the checker says no when it should, and says why.
"""

from __future__ import annotations

import pytest

from cubesat.common import contract
from cubesat.common.topics import TOPICS

SHAPE = contract.obj(
    {
        "n": contract.NUMBER,
        "i": contract.INTEGER_N,
        "s": contract.enum(["a", "b"]),
        "list": contract.array(contract.STRING),
        "inner": contract.obj({"flag": contract.BOOLEAN}, null=True),
        "maybe": contract.STRING,
    },
    optional=("maybe",),
)
GOOD = {"n": 1.5, "i": None, "s": "a", "list": ["x"], "inner": {"flag": True}}


def test_a_conforming_payload_has_no_errors():
    assert contract.validate(SHAPE, GOOD) == []
    assert contract.validate(SHAPE, {**GOOD, "inner": None, "maybe": "here"}) == []


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"n": "1"}, "$.n: str '1' is not number"),
        ({"n": True}, "$.n: bool True is not number"),
        ({"i": 1.5}, "$.i: float 1.5 is not integer/null"),
        ({"s": "c"}, "$.s: 'c' not in ['a', 'b']"),
        ({"list": ["x", 2]}, "$.list[1]: int 2 is not string"),
        ({"inner": {"flag": 1}}, "$.inner.flag: int 1 is not boolean"),
        ({"surprise": 1}, "$: unexpected 'surprise'"),
    ],
)
def test_each_kind_of_breach_is_named(change, error):
    assert contract.validate(SHAPE, {**GOOD, **change}) == [error]


def test_a_missing_required_key_is_named():
    body = dict(GOOD)
    del body["n"]
    assert contract.validate(SHAPE, body) == ["$: missing 'n'"]


def test_an_open_object_checks_its_values_against_additional_properties():
    units = {"type": "object", "additionalProperties": contract.STRING}
    assert contract.validate(units, {"cubesat@adcs.service": "active"}) == []
    assert contract.validate(units, {"cubesat@adcs.service": 1}) == [
        "$.cubesat@adcs.service: int 1 is not string"
    ]


def test_any_of_passes_on_one_match_and_reports_the_closest_miss():
    either = {"anyOf": [contract.obj({"a": contract.NUMBER}), contract.obj({"b": contract.NUMBER})]}
    assert contract.validate(either, {"b": 2}) == []
    (error,) = contract.validate(either, {"a": "x"})
    assert error.startswith("$: matches no allowed shape; closest: $.a: str")


def test_an_unsupported_keyword_fails_loudly_rather_than_passing_everything():
    with pytest.raises(ValueError, match="unsupported schema keywords"):
        contract.validate({"minimum": 0}, 5)
    with pytest.raises(ValueError, match="unsupported type"):
        contract.validate({"type": "date"}, 5)


def test_every_topic_a_ground_client_can_see_has_a_schema():
    for key in TOPICS:
        if key != "host_command":
            assert contract.schema_for(key)
    with pytest.raises(KeyError):
        contract.schema_for("host_command")


def test_the_enums_are_the_satellites_own():
    # Read off the Python enums, never retyped: a profile added in states.py
    # reaches the dashboard's contract with no second edit.
    assert contract.PROFILES == ["GROUND", "FLIGHT", "MAINTENANCE"]
    assert "unknown" in contract.NETWORK_MODES
    assert contract.MISSION_STATES[0] == "BOOT"


def test_every_kind_of_value_has_a_type_check():
    for kind, value in [
        ("null", None),
        ("boolean", False),
        ("integer", 3),
        ("number", 3),
        ("string", ""),
        ("array", []),
        ("object", {}),
    ]:
        assert contract.validate({"type": kind}, value) == []
