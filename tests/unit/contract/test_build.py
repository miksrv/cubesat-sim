"""The contract document the dashboard is tested against."""

from __future__ import annotations

import json

import pytest

from cubesat.common import contract
from cubesat.common.topics import RETAINED, TOPICS
from cubesat.comms import compact
from cubesat.comms import service as comms
from cubesat.contract import __main__ as entry
from cubesat.contract import build
from cubesat.dhs import service as dhs
from cubesat.obc import commands
from cubesat.payload import service as payload


def test_the_document_carries_both_versions_and_every_public_topic():
    document = build.build()
    assert document["contract_version"] == contract.CONTRACT_VERSION
    assert document["satellite_version"]
    assert set(document["topics"]) == set(TOPICS) - {"host_command"}
    status = document["topics"]["obc_status"]
    assert status["topic"] == TOPICS["obc_status"]
    assert status["retained"] is (TOPICS["obc_status"] in RETAINED)
    assert document["topics"]["command"]["schema"] is contract.COMMAND_ENVELOPE


def test_every_line_is_what_the_radio_actually_relays():
    for entry_ in build.build()["commands"]:
        for line in entry_["lines"]:
            translated = compact.translate(line["line"])
            assert translated is not None
            assert json.loads(translated.json) == line["json"]


def test_every_radio_verb_is_in_the_contract():
    # The compact table is the radio vocabulary; a verb added there and not
    # here would be a command the dashboard's console has never heard of.
    # `lora` is the undocumented old spelling of `beacon`, kept on purpose.
    spelled = {
        line["line"].split()[0] for entry_ in build.build()["commands"] for line in entry_["lines"]
    }
    assert spelled == set(compact._TABLE) - {"lora"}


def test_every_command_has_a_service_that_handles_it():
    # A command in the document that nobody listens for is a console left waiting.
    handled = commands.HANDLED | comms.HANDLED | payload.HANDLED | dhs.HANDLED
    assert handled == {entry_["command"] for entry_ in contract.COMMANDS}


def test_commands_without_a_compact_spelling_have_no_radio_path():
    commands = {entry_["command"]: entry_ for entry_ in build.build()["commands"]}
    assert commands["delete_mission"]["radio"] is False
    assert commands["get_telemetry"]["radio"] is False
    assert commands["ping"]["query"] is True
    assert commands["reboot"]["radio"] is True


def test_a_line_the_radio_refuses_fails_the_build(monkeypatch):
    monkeypatch.setattr(
        contract, "COMMANDS", [{"command": "safe_mode", "handler": "OBC", "lines": ["dance"]}]
    )
    with pytest.raises(ValueError, match="not something the radio accepts"):
        build.build()


def test_a_line_that_means_another_command_fails_the_build(monkeypatch):
    monkeypatch.setattr(
        contract, "COMMANDS", [{"command": "safe_mode", "handler": "OBC", "lines": ["recover"]}]
    )
    with pytest.raises(ValueError, match="is recover, not safe_mode"):
        build.build()


def test_the_entry_point_writes_the_document_as_json(capsys):
    entry.main()
    document = json.loads(capsys.readouterr().out)
    assert document["contract_version"] == contract.CONTRACT_VERSION
