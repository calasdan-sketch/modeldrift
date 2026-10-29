"""Probe-set validation and hashing."""

import copy
import json

import pytest

from modeldrift.probes import (
    EXAMPLE_PROBES,
    ProbeError,
    load_probe_set,
    probe_set_hash,
    validate_probe_set,
)


def test_example_set_validates_and_hashes():
    probe_set = validate_probe_set(copy.deepcopy(EXAMPLE_PROBES))
    assert len(probe_set["probes"]) == 11
    assert EXAMPLE_PROBES["name"] == "modeldrift-standard"
    h = probe_set_hash(probe_set)
    assert len(h) == 64
    # Stable across runs.
    assert probe_set_hash(validate_probe_set(copy.deepcopy(EXAMPLE_PROBES))) == h


def test_hash_changes_on_prompt_param_or_rule_change():
    base = validate_probe_set(copy.deepcopy(EXAMPLE_PROBES))
    base_hash = probe_set_hash(base)

    changed = copy.deepcopy(EXAMPLE_PROBES)
    changed["probes"][0]["prompt"] = "What is 17 + 26? Reply with just the number."
    assert probe_set_hash(validate_probe_set(changed)) != base_hash

    changed = copy.deepcopy(EXAMPLE_PROBES)
    changed["probes"][0]["temperature"] = 0.7
    assert probe_set_hash(validate_probe_set(changed)) != base_hash

    # Similarity threshold lives on a similarity probe (find by type,
    # not index — the standard set order is not the test's business).
    sim_idx = next(
        i for i, p in enumerate(EXAMPLE_PROBES["probes"])
        if p["match"]["type"] == "similarity"
    )
    changed = copy.deepcopy(EXAMPLE_PROBES)
    changed["probes"][sim_idx]["match"]["threshold"] = 0.5
    assert probe_set_hash(validate_probe_set(changed)) != base_hash

    # Samples are hashed too: changing the sample count changes
    # what is measured, so it must force a re-baseline.
    changed = copy.deepcopy(EXAMPLE_PROBES)
    changed["probes"][0]["samples"] = 1
    assert probe_set_hash(validate_probe_set(changed)) != base_hash


def test_hash_ignores_name_only_change():
    base = validate_probe_set(copy.deepcopy(EXAMPLE_PROBES))
    renamed = copy.deepcopy(EXAMPLE_PROBES)
    renamed["name"] = "a totally different name"
    assert probe_set_hash(validate_probe_set(renamed)) == probe_set_hash(base)


def test_rejects_duplicate_ids():
    doc = copy.deepcopy(EXAMPLE_PROBES)
    doc["probes"][1]["id"] = doc["probes"][0]["id"]
    with pytest.raises(ProbeError, match="duplicate"):
        validate_probe_set(doc)


def test_rejects_empty_and_missing():
    with pytest.raises(ProbeError):
        validate_probe_set({"version": 1, "probes": []})
    with pytest.raises(ProbeError):
        validate_probe_set({"version": 1})
    with pytest.raises(ProbeError):
        validate_probe_set("not an object")


def test_rejects_bad_match_rules():
    doc = copy.deepcopy(EXAMPLE_PROBES)
    doc["probes"][0]["match"] = {"type": "vibes"}
    with pytest.raises(ProbeError, match="unknown match type"):
        validate_probe_set(doc)
    # Threshold validation lives on similarity probes (exact probes
    # carry no threshold — find one by type, not index).
    sim_idx = next(
        i for i, p in enumerate(EXAMPLE_PROBES["probes"])
        if p["match"]["type"] == "similarity"
    )
    doc = copy.deepcopy(EXAMPLE_PROBES)
    doc["probes"][sim_idx]["match"]["threshold"] = 1.5
    with pytest.raises(ProbeError, match="threshold"):
        validate_probe_set(doc)
    doc = copy.deepcopy(EXAMPLE_PROBES)
    doc["probes"][0]["match"] = {"type": "contains"}
    with pytest.raises(ProbeError, match="value"):
        validate_probe_set(doc)
    doc = copy.deepcopy(EXAMPLE_PROBES)
    doc["probes"][0]["match"] = {"type": "fields", "fields": {}}
    with pytest.raises(ProbeError, match="fields"):
        validate_probe_set(doc)


def test_rejects_bad_params():
    doc = copy.deepcopy(EXAMPLE_PROBES)
    doc["probes"][0]["temperature"] = 5
    with pytest.raises(ProbeError, match="temperature"):
        validate_probe_set(doc)
    doc = copy.deepcopy(EXAMPLE_PROBES)
    doc["probes"][0]["max_tokens"] = 0
    with pytest.raises(ProbeError, match="max_tokens"):
        validate_probe_set(doc)
    doc = copy.deepcopy(EXAMPLE_PROBES)
    doc["probes"][0]["prompt"] = "   "
    with pytest.raises(ProbeError, match="prompt"):
        validate_probe_set(doc)
    doc = copy.deepcopy(EXAMPLE_PROBES)
    doc["version"] = 99
    with pytest.raises(ProbeError, match="version"):
        validate_probe_set(doc)


def test_defaults_applied():
    doc = {"version": 1, "probes": [{"id": "x", "prompt": "hi"}]}
    probe_set = validate_probe_set(doc)
    probe = probe_set["probes"][0]
    assert probe["temperature"] == 0
    assert probe["max_tokens"] == 256
    assert probe["samples"] == 3
    assert probe["match"] == {"type": "exact"}


def test_rejects_bad_samples():
    doc = {"version": 1, "probes": [
        {"id": "x", "prompt": "hi", "samples": 0}]}
    with pytest.raises(ProbeError, match="samples"):
        validate_probe_set(doc)
    doc = {"version": 1, "probes": [
        {"id": "x", "prompt": "hi", "samples": 11}]}
    with pytest.raises(ProbeError, match="samples"):
        validate_probe_set(doc)


def test_not_contains_match():
    doc = {"version": 1, "probes": [
        {"id": "x", "prompt": "hi",
         "match": {"type": "not_contains", "value": "secret"}}]}
    probe_set = validate_probe_set(doc)
    assert probe_set["probes"][0]["match"] == {
        "type": "not_contains", "value": "secret"}


def test_load_missing_file(tmp_path):
    with pytest.raises(ProbeError, match="not found"):
        load_probe_set(tmp_path / "nope.json")


def test_load_roundtrip(tmp_path):
    path = tmp_path / "probes.json"
    path.write_text(json.dumps(EXAMPLE_PROBES), encoding="utf-8")
    probe_set = load_probe_set(path)
    assert probe_set["hash"]
    assert probe_set["path"] == str(path)
