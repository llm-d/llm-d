"""Validate usage-record examples against usage-record.v1.json."""

from pathlib import Path

import jsonschema
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = REPO_ROOT / "docs" / "api-reference" / "usage-record.v1.json"


def load_schema():
    import json

    return json.loads(SCHEMA_PATH.read_text())


def validator():
    return jsonschema.Draft202012Validator(load_schema())


def record(**overrides):
    base = {
        "schema_version": 1,
        "request_id": "3f2a",
        "tenant_id": "northwind",
        "model": "food-review",
        "prompt_tokens": 7,
        "completion_tokens": 10,
        "total_tokens": 17,
        "outcome": "completed",
    }
    base.update(overrides)
    return base


# The four finished-request shapes from the usage-record strategy:
# a completed engine usage, a success with no usage object, a shed, and an error.
FINISHED_REQUESTS = [
    record(),
    record(prompt_tokens=0, completion_tokens=0, total_tokens=0),
    record(request_id="shed-1", prompt_tokens=0, completion_tokens=0, total_tokens=0, outcome="shed"),
    record(request_id="err-1", prompt_tokens=0, completion_tokens=0, total_tokens=0, outcome="error"),
]


def test_finished_requests_match_schema_version_1():
    checker = validator()
    for finished in FINISHED_REQUESTS:
        assert finished["schema_version"] == 1
        checker.validate(finished)


def test_empty_request_id_is_valid_and_not_replaced():
    finished = record(request_id="")
    validator().validate(finished)
    assert finished["request_id"] == ""


def test_removing_outcome_fails_validation():
    checker = validator()
    for finished in FINISHED_REQUESTS:
        broken = dict(finished)
        del broken["outcome"]
        with pytest.raises(jsonschema.ValidationError):
            checker.validate(broken)
