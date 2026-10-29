"""Comparison rules and the weekly drift index."""

from modeldrift.compare import (
    compare_all,
    compare_probe,
    compute_index,
    normalize,
    similarity,
)


def _probe(pid="p1", match=None, prompt="q"):
    return {
        "id": pid, "prompt": prompt, "temperature": 0, "max_tokens": 64,
        "match": match or {"type": "exact"},
    }


def test_normalize_collapses_whitespace():
    assert normalize("  a\n\n b\t c ") == "a b c"


def test_similarity_bounds():
    assert similarity("hello world", "hello world") == 1.0
    assert similarity("hello", "goodbye") < 0.5
    assert similarity("", "") == 1.0
    assert similarity("x", "") == 0.0


def test_exact_is_whitespace_insensitive():
    probe = _probe(match={"type": "exact"})
    assert compare_probe(probe, "42", {"probe_id": "p1", "output": "  42\n"})["verdict"] == "UNCHANGED"
    changed = compare_probe(probe, "42", {"probe_id": "p1", "output": "43"})
    assert changed["verdict"] == "CHANGED"
    assert changed["diff"]  # a diff is attached


def test_similarity_threshold():
    probe = _probe(match={"type": "similarity", "threshold": 0.9})
    same = compare_probe(
        probe,
        "Photosynthesis converts sunlight into chemical energy.",
        {"probe_id": "p1",
         "output": "Photosynthesis converts sunlight into chemical energy."},
    )
    assert same["verdict"] == "UNCHANGED"
    drifted = compare_probe(
        probe,
        "Photosynthesis converts sunlight into chemical energy.",
        {"probe_id": "p1", "output": "The mitochondria is the powerhouse of the cell."},
    )
    assert drifted["verdict"] == "CHANGED"


def test_contains():
    probe = _probe(match={"type": "contains", "value": "Paris"})
    assert compare_probe(probe, "Paris", {"probe_id": "p1", "output": "The city is Paris, France."})["verdict"] == "UNCHANGED"
    assert compare_probe(probe, "Paris", {"probe_id": "p1", "output": "The city is Lyon."})["verdict"] == "CHANGED"


def test_fields_exact_and_similarity():
    probe = _probe(match={"type": "fields", "fields": {"status": "exact", "note": "similarity"}, "threshold": 0.9})
    base = '{"status": "ok", "note": "hello world"}'
    assert compare_probe(probe, base, {"probe_id": "p1", "output": '{"status": "ok", "note": "hello world"}'})["verdict"] == "UNCHANGED"
    changed = compare_probe(probe, base, {"probe_id": "p1", "output": '{"status": "fail", "note": "hello world"}'})
    assert changed["verdict"] == "CHANGED"
    assert "status" in changed["detail"]
    missing = compare_probe(probe, base, {"probe_id": "p1", "output": '{"status": "ok"}'})
    assert missing["verdict"] == "CHANGED"
    assert "missing" in missing["detail"]
    not_json = compare_probe(probe, base, {"probe_id": "p1", "output": "not json"})
    assert not_json["verdict"] == "CHANGED"
    assert "not valid JSON" in not_json["detail"]


def test_error_entry_is_error_not_drift():
    probe = _probe()
    result = compare_probe(probe, "42", {"probe_id": "p1", "error": "HTTP 500"})
    assert result["verdict"] == "ERROR"
    assert result["similarity"] is None


def test_compare_all_missing_run_probe_is_error():
    probes = [_probe("a"), _probe("b")]
    baseline = [{"probe_id": "a", "output": "1"}, {"probe_id": "b", "output": "2"}]
    run = [{"probe_id": "a", "output": "1"}]
    results = compare_all(probes, baseline, run)
    assert results[0]["verdict"] == "UNCHANGED"
    assert results[1]["verdict"] == "ERROR"


def test_compute_index_definition():
    # 1 of 4 changed -> 25.0; errors excluded from the denominator.
    comparisons = [
        {"verdict": "CHANGED"}, {"verdict": "UNCHANGED"},
        {"verdict": "UNCHANGED"}, {"verdict": "UNCHANGED"},
        {"verdict": "ERROR"},
    ]
    info = compute_index(comparisons)
    assert info["index"] == 25.0
    assert info["changed"] == 1
    assert info["unchanged"] == 3
    assert info["errors"] == 1
    assert info["comparable"] == 4


def test_compute_index_edge_cases():
    assert compute_index([{"verdict": "UNCHANGED"}])["index"] == 0.0
    assert compute_index([{"verdict": "ERROR"}])["index"] is None
    assert compute_index([])["index"] is None
