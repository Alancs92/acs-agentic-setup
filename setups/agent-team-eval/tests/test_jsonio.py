"""The shared JSON helpers: a missing or broken file reads as empty, and writes are atomic."""

from __future__ import annotations

import json

import pytest

from harness.jsonio import parse_jsonl, read_json, read_json_strict, read_jsonl, write_json, write_text


def test_a_missing_broken_or_non_object_file_reads_as_empty(tmp_path):
    (tmp_path / "broken.json").write_text('{"half": ')
    (tmp_path / "list.json").write_text("[1, 2]")

    assert read_json(tmp_path / "missing.json") == {}
    assert read_json(tmp_path / "broken.json") == {}
    assert read_json(tmp_path / "list.json") == {}


def test_read_json_neither_follows_a_link_nor_waits_on_a_fifo(tmp_path):
    """Review 6, N4: result.json, status.json and metrics.json are in the run dir, which the
    run can write. A link there (to a file outside) or a FIFO reads as empty, at once."""
    import os

    outside = tmp_path / "outside.json"
    outside.write_text('{"score": 1}')
    (tmp_path / "linked.json").symlink_to(outside)
    os.mkfifo(tmp_path / "fifo.json")
    (tmp_path / "plain.json").write_text('{"a": 1}')

    assert read_json(tmp_path / "linked.json") == {}
    assert read_json(tmp_path / "fifo.json") == {}  # would block forever if opened without O_NONBLOCK
    assert read_json(tmp_path / "plain.json") == {"a": 1}


def test_writes_make_the_folder_and_leave_no_temporary_file(tmp_path):
    target = tmp_path / "a" / "b" / "state.json"

    write_json(target, {"x": 1})
    write_text(tmp_path / "a" / "note.md", "hello\n")

    assert json.loads(target.read_text()) == {"x": 1}
    assert read_json(target) == {"x": 1}
    assert (tmp_path / "a" / "note.md").read_text() == "hello\n"
    assert sorted(p.name for p in (tmp_path / "a").rglob("*")) == ["b", "note.md", "state.json"]


def test_json_lines_skip_broken_and_non_object_lines(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_bytes(b'{"a": 1}\n{"half": \n[1, 2]\n\n"text"\n{"b": "\xff"}\n{"c": 3}')

    assert read_jsonl(path) == [{"a": 1}, {"b": "\ufffd"}, {"c": 3}]


def test_json_lines_text_parses_the_same_way_as_a_file():
    assert parse_jsonl('noise\n{"type": "a"}\n[1]\n{"type": "b"}\n') == [{"type": "a"}, {"type": "b"}]
    assert parse_jsonl("") == []


def test_a_missing_json_lines_file_reads_as_no_records(tmp_path):
    assert read_jsonl(tmp_path / "missing.jsonl") == []
    assert read_jsonl(tmp_path) == []  # a folder cannot be read either


def test_the_strict_reader_says_why_a_file_cannot_be_used(tmp_path):
    (tmp_path / "ok.json").write_text('{"a": 1}')
    (tmp_path / "broken.json").write_text('{"half": ')
    (tmp_path / "list.json").write_text("[1, 2]")

    assert read_json_strict(tmp_path / "ok.json") == {"a": 1}
    with pytest.raises(FileNotFoundError):
        read_json_strict(tmp_path / "missing.json")
    with pytest.raises(ValueError, match="Expecting value"):
        read_json_strict(tmp_path / "broken.json")
    with pytest.raises(ValueError, match="not a JSON object"):
        read_json_strict(tmp_path / "list.json")


def test_write_text_never_follows_a_planted_temp_link(tmp_path):
    from harness.jsonio import write_text

    victim = tmp_path / "victim"
    victim.write_text("keep")
    (tmp_path / "out.json.tmp").symlink_to(victim)

    write_text(tmp_path / "out.json", "new")

    assert victim.read_text() == "keep"
    assert (tmp_path / "out.json").read_text() == "new"


def test_write_text_replaces_a_link_at_the_target_without_following_it(tmp_path):
    from harness.jsonio import write_text

    victim = tmp_path / "victim"
    victim.write_text("keep")
    (tmp_path / "out.json").symlink_to(victim)

    write_text(tmp_path / "out.json", "new")

    assert victim.read_text() == "keep"
    assert not (tmp_path / "out.json").is_symlink()
