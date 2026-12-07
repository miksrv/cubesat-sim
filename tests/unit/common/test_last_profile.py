"""``last-profile``: the file HOSTD writes and two readers read.

It is written on the way out of a run that may be cut short at any moment, so
every test here is about tolerating what a half-written or older file can say.
"""

from __future__ import annotations

import json
import os

import pytest

from cubesat.common import last_profile


@pytest.fixture
def path(tmp_path):
    return tmp_path / "last-profile"


def test_a_round_trip_keeps_every_field(path):
    written = last_profile.PreviousRun(
        profile="FLIGHT",
        written_at=1_788_000_000.0,
        ttl_expires_at=1_788_003_600.0,
        mission_label="walk to work",
        resume_count=2,
        ended_by="reboot",
    )
    last_profile.write(path, written)
    assert last_profile.read(path) == written


def test_the_pre_2026_09_03_spelling_still_parses(path):
    # A satellite upgraded in the field has this file on its card, and the first
    # thing the new build does is read it.
    path.write_text("FLIGHT\n")
    previous = last_profile.read(path)
    assert previous.profile == "FLIGHT"
    assert previous.resume_count == 0
    assert previous.ttl_expires_at is None


def test_a_missing_file_is_not_an_error(path):
    assert last_profile.read(path) is None


def test_an_empty_file_says_nothing(path):
    path.write_text("   \n")
    assert last_profile.read(path) is None


def test_a_json_document_that_is_not_an_object_says_nothing(path):
    path.write_text("[1, 2, 3]")
    assert last_profile.read(path) is None


def test_a_field_of_the_wrong_type_is_dropped_and_the_rest_survives(path):
    # Half of this file is worth more than none of it: the profile name is what
    # the resume rule needs, and a mangled TTL must not take it down with it.
    path.write_text(
        json.dumps(
            {
                "profile": "FLIGHT",
                "written_at": "yesterday",
                "ttl_expires_at": True,
                "mission_label": 7,
                "resume_count": "many",
                "ended_by": 1,
            }
        )
    )
    previous = last_profile.read(path)
    assert previous.profile == "FLIGHT"
    assert previous.written_at is None
    assert previous.ttl_expires_at is None
    assert previous.mission_label is None
    assert previous.resume_count == 0
    assert previous.ended_by is None


def test_an_unreadable_file_reads_as_nothing(tmp_path):
    # A directory where the file should be: what HOSTD does about it is report
    # and carry on, so this must not raise.
    assert last_profile.read(tmp_path) is None


def test_a_profile_name_is_never_coerced_into_an_enum(path):
    # A file naming a profile this build no longer defines has to parse; whether
    # it means anything is the caller's decision — see obc/resume.py.
    path.write_text(json.dumps({"profile": "SCIENCE"}))
    assert last_profile.read(path).profile == "SCIENCE"


def test_bytes_that_are_not_utf8_read_as_nothing(path):
    # A card that corrupted the file: HOSTD reads it in on_start, and raising
    # there would be a crash loop over a file that is only evidence.
    path.write_bytes(b"\xff\xfe\x00garbage")
    assert last_profile.read(path) is None


def test_a_write_leaves_no_temporary_file_behind(path):
    last_profile.write(path, last_profile.PreviousRun("FLIGHT"))
    assert sorted(p.name for p in path.parent.iterdir()) == [path.name]


def test_a_write_replaces_the_file_rather_than_rewriting_it(path, monkeypatch):
    # Renamed over, never truncated in place: a brownout mid-write must leave
    # the old record or the new one, never an empty file.
    last_profile.write(path, last_profile.PreviousRun("GROUND"))
    replaced = []
    real_replace = os.replace
    synced = []
    real_fsync = os.fsync

    def replace(src, dst):
        # At the moment of the rename the old record is still whole, and the
        # new one has already been pushed to the card.
        assert last_profile.read(path).profile == "GROUND"
        assert synced
        replaced.append((os.path.basename(src), os.path.basename(dst)))
        real_replace(src, dst)

    def fsync(fd):
        synced.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(last_profile.os, "replace", replace)
    monkeypatch.setattr(last_profile.os, "fsync", fsync)

    last_profile.write(path, last_profile.PreviousRun("FLIGHT"))

    assert replaced == [(f".{path.name}.tmp", path.name)]
    assert last_profile.read(path).profile == "FLIGHT"


def test_a_stale_temporary_file_is_cleared_first(path):
    # Left by a write a brownout interrupted: O_EXCL would refuse it forever.
    path.with_name(f".{path.name}.tmp").write_text("half a recor")
    last_profile.write(path, last_profile.PreviousRun("FLIGHT"))
    assert last_profile.read(path).profile == "FLIGHT"
    assert not path.with_name(f".{path.name}.tmp").exists()


def test_a_planted_link_at_the_temporary_name_is_not_written_through(path, tmp_path):
    # The link is removed rather than followed: what it points at is untouched.
    target = tmp_path / "elsewhere"
    target.write_text("precious")
    path.with_name(f".{path.name}.tmp").symlink_to(target)
    last_profile.write(path, last_profile.PreviousRun("FLIGHT"))
    assert target.read_text() == "precious"
    assert last_profile.read(path).profile == "FLIGHT"


def test_a_failed_write_cleans_up_and_keeps_the_old_record(path, monkeypatch):
    last_profile.write(path, last_profile.PreviousRun("GROUND"))

    def refuse(_src, _dst):
        raise OSError("card full")

    monkeypatch.setattr(last_profile.os, "replace", refuse)

    with pytest.raises(OSError, match="card full"):
        last_profile.write(path, last_profile.PreviousRun("FLIGHT"))

    assert last_profile.read(path).profile == "GROUND"
    assert sorted(p.name for p in path.parent.iterdir()) == [path.name]
