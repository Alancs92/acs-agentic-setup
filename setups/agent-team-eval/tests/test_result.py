"""R1: result.json must match architectures/result.schema.json, or the run is invalid-output."""

from __future__ import annotations

import json

from harness.result import check_result

GOOD = {
    "task_id": "t1",
    "findings": [
        {
            "id": "F1",
            "severity": "high",
            "file": "src/app.py",
            "line": 12,
            "title": "Unchecked index",
            "description": "The loop reads one past the end of the list.",
        },
        {
            "id": "F2",
            "severity": "info",
            "file": "README.md",
            "line": None,
            "title": "Docs gap",
            "description": "The new flag is not documented.",
        },
    ],
    "assumptions": ["The base branch is the target branch."],
    "summary": "One real bug and one docs gap.",
}


def write(tmp_path, data) -> object:
    path = tmp_path / "result.json"
    path.write_text(data if isinstance(data, str) else json.dumps(data))
    return path


def test_a_result_that_matches_the_contract_is_valid(tmp_path):
    check = check_result(write(tmp_path, GOOD), architecture="a-solo")

    assert check.valid, check.errors
    assert check.data["findings"][0]["id"] == "F1"


def test_the_harness_fills_in_the_architecture_not_the_agent(tmp_path):
    check = check_result(write(tmp_path, {**GOOD, "architecture": "made-up"}), architecture="b-hub-and-spoke")

    assert check.valid
    assert check.data["architecture"] == "b-hub-and-spoke"


def test_an_unknown_severity_is_invalid_and_the_error_names_the_place(tmp_path):
    bad = json.loads(json.dumps(GOOD))
    bad["findings"][0]["severity"] = "important"

    check = check_result(write(tmp_path, bad), architecture="a-solo")

    assert not check.valid
    assert any("findings/0/severity" in e for e in check.errors)


def test_a_missing_required_field_is_invalid(tmp_path):
    bad = {k: v for k, v in GOOD.items() if k != "summary"}

    check = check_result(write(tmp_path, bad), architecture="a-solo")

    assert not check.valid
    assert any("summary" in e for e in check.errors)


def test_a_line_must_be_a_positive_integer_or_null(tmp_path):
    bad = json.loads(json.dumps(GOOD))
    bad["findings"][0]["line"] = "12"

    assert not check_result(write(tmp_path, bad), architecture="a-solo").valid


def test_text_that_is_not_json_is_invalid(tmp_path):
    check = check_result(write(tmp_path, "{not json"), architecture="a-solo")

    assert not check.valid
    assert "not valid JSON" in check.errors[0]


def test_the_schema_itself_is_valid_draft_2020_12():
    from jsonschema import Draft202012Validator

    from harness.result import SCHEMA_PATH

    schema = json.loads(SCHEMA_PATH.read_text())
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    Draft202012Validator.check_schema(schema)
