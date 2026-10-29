"""Text/JSON rendering and the local weekly index file."""

from datetime import date

from modeldrift.report import (
    read_index,
    render_index_text,
    render_json,
    render_text,
    update_index,
    week_monday,
)


def _comparisons():
    return [
        {"probe_id": "a", "verdict": "CHANGED", "similarity": 0.5,
         "detail": "exact output differs",
         "diff": ["--- baseline", "+++ current", "-old", "+new"],
         "baseline": "old", "current": "new"},
        {"probe_id": "b", "verdict": "UNCHANGED", "similarity": 1.0,
         "detail": "exact output matches", "diff": [],
         "baseline": "x", "current": "x"},
    ]


def test_week_monday_known_date():
    # 2026-10-28 is a Wednesday; its week starts Monday 2026-10-26.
    assert week_monday(date(2026, 10, 28)) == "2026-10-26"
    assert week_monday(date(2026, 10, 26)) == "2026-10-26"


def test_render_text_alert_and_quiet():
    info = {"index": 50.0, "changed": 1, "unchanged": 1, "errors": 0,
            "total": 2, "comparable": 2}
    text = render_text("m", "http://e/v1", info, _comparisons(), 0.0, "abc123")
    assert "drift index: 50.00" in text
    assert "DRIFT ALERT" in text
    assert "CHANGED a" in text
    assert "UNCHANGED b" in text
    quiet = render_text("m", "http://e/v1", info, _comparisons(), 99.0, "abc123")
    assert "no drift alert" in quiet


def test_render_text_no_comparable():
    info = {"index": None, "changed": 0, "unchanged": 0, "errors": 1,
            "total": 1, "comparable": 0}
    text = render_text("m", "http://e/v1", info,
                       [{"probe_id": "a", "verdict": "ERROR", "detail": "boom",
                         "diff": [], "baseline": "x", "current": None}],
                       0.0, "abc123")
    assert "n/a" in text
    assert "ERROR a: boom" in text


def test_render_json_shape():
    info = {"index": 50.0, "changed": 1, "unchanged": 1, "errors": 0,
            "total": 2, "comparable": 2}
    doc = render_json("m", "http://e/v1", info, _comparisons(), 0.0,
                      "abc123", True)
    assert doc["drift_index"] == 50.0
    assert doc["alert"] is True
    assert len(doc["probes"]) == 2


def test_index_upsert_and_sort(tmp_path):
    path = tmp_path / "index.json"
    info = {"index": 25.0, "changed": 1, "unchanged": 3, "errors": 0,
            "total": 4, "comparable": 4}
    entry = update_index(path, "model-b", info, day=date(2026, 10, 28))
    assert entry["week"] == "2026-10-26"
    update_index(path, "model-a", info, day=date(2026, 10, 28))
    # Same model + week replaces (no duplicates).
    update_index(path, "model-b",
                 {"index": 0.0, "changed": 0, "unchanged": 4, "errors": 0,
                  "total": 4, "comparable": 4},
                 day=date(2026, 10, 28))
    doc = read_index(path)
    assert len(doc["entries"]) == 2
    assert doc["entries"][0]["model"] == "model-a"  # sorted by model
    assert doc["entries"][1]["index"] == 0.0


def test_index_none_writes_nothing(tmp_path):
    path = tmp_path / "index.json"
    info = {"index": None, "changed": 0, "unchanged": 0, "errors": 1,
            "total": 1, "comparable": 0}
    assert update_index(path, "m", info) is None
    assert not path.exists()


def test_render_index_text():
    assert "no index entries" in render_index_text({"entries": []})
    text = render_index_text({"entries": [
        {"model": "m", "week": "2026-10-26", "index": 25.0, "changed": 1,
         "unchanged": 3, "errors": 0, "probes_total": 4},
    ]})
    assert "week of 2026-10-26: 25.00" in text
