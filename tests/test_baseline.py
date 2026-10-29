"""Baseline/run storage and identity rules."""

import pytest

from modeldrift.baseline import (
    BaselineError,
    build_baseline,
    build_run,
    check_identity,
    read_baseline,
    read_run,
    write_baseline,
    write_run,
)


def _baseline():
    return build_baseline(
        "model-x", "http://localhost:8080/v1", "abc123", 1,
        [{"probe_id": "a", "output": "1"}],
    )


def test_baseline_roundtrip(tmp_path):
    path = tmp_path / "baseline.json"
    write_baseline(path, _baseline())
    doc = read_baseline(path)
    assert doc["model"] == "model-x"
    assert doc["results"][0]["output"] == "1"


def test_baseline_refuses_overwrite_without_force(tmp_path):
    path = tmp_path / "baseline.json"
    write_baseline(path, _baseline())
    with pytest.raises(BaselineError, match="already exists"):
        write_baseline(path, _baseline())
    write_baseline(path, _baseline(), force=True)  # forced overwrite works


def test_baseline_missing_and_corrupt(tmp_path):
    with pytest.raises(BaselineError, match="not found"):
        read_baseline(tmp_path / "nope.json")
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(BaselineError):
        read_baseline(bad)


def test_identity_match_and_mismatches():
    base = _baseline()
    check_identity(base, "model-x", "http://localhost:8080/v1", "abc123")
    # Trailing slash on the endpoint is tolerated.
    check_identity(base, "model-x", "http://localhost:8080/v1/", "abc123")
    with pytest.raises(BaselineError, match="model mismatch"):
        check_identity(base, "model-y", "http://localhost:8080/v1", "abc123")
    with pytest.raises(BaselineError, match="endpoint mismatch"):
        check_identity(base, "model-x", "http://other:8080/v1", "abc123")
    with pytest.raises(BaselineError, match="probe set changed"):
        check_identity(base, "model-x", "http://localhost:8080/v1", "zzz")


def test_run_roundtrip(tmp_path):
    path = tmp_path / "run.json"
    run = build_run("model-x", "http://localhost:8080/v1", "abc123",
                    [{"probe_id": "a", "output": "1"}])
    write_run(path, run)
    doc = read_run(path)
    assert doc["probe_set_hash"] == "abc123"
    write_run(path, run)  # runs always overwrite
