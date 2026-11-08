"""Round 3: calibrate noise profile, length-shift warning, markdown report."""

import json

from test_stability import RotatingServer, _write_probes
from modeldrift.cli import main


# --- M1: calibrate ---

def test_calibrate_flags_rotating_probe_and_writes_nothing(
        tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    probes = _write_probes(tmp_path / "probes.json", [
        {"id": "steady", "prompt": "s?", "samples": 3},
        {"id": "rotating", "prompt": "r?", "samples": 3},
    ])
    # samples=3 cycling [A, B]: run 1 = A,B,A (A), run 2 = B,A,B (B),
    # run 3 = A,B,A (A) -> the run majority changes between runs.
    with RotatingServer({"s?": ["yes"], "r?": ["A", "B"]}) as server:
        code = main(["calibrate", "--probes", probes, "--endpoint",
                     server.endpoint, "--model", "m", "--runs", "3"])
    captured = capsys.readouterr()
    assert code == 0
    assert "2 probes x 3 samples x 3 runs = 18 calls" in captured.err
    lines = captured.out.splitlines()
    rotating = next(l for l in lines if "rotating" in l)
    steady = next(l for l in lines if "steady" in l)
    assert "UNSTABLE on this provider" in rotating
    assert "2/3" in rotating
    assert "UNSTABLE" not in steady and "3/3" in steady
    assert sorted(p.name for p in tmp_path.iterdir()) == ["probes.json"]


def test_calibrate_json(tmp_path, capsys):
    probes = _write_probes(tmp_path / "probes.json", [
        {"id": "rotating", "prompt": "r?", "samples": 3}])
    with RotatingServer({"r?": ["A", "B", "C"]}) as server:
        code = main(["calibrate", "--probes", probes, "--endpoint",
                     server.endpoint, "--model", "m", "--runs", "2",
                     "--json"])
    assert code == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["runs"] == 2 and doc["calls"] == 6
    assert doc["probes"][0]["stable_runs"] == 0
    assert doc["probes"][0]["unstable"] is True


def test_calibrate_runs_range_and_endpoint_error(tmp_path, capsys):
    probes = _write_probes(tmp_path / "probes.json", [
        {"id": "a", "prompt": "a?", "samples": 1}])
    assert main(["calibrate", "--probes", probes, "--model", "m",
                 "--runs", "1"]) == 2
    assert main(["calibrate", "--probes", probes, "--model", "m",
                 "--runs", "11"]) == 2
    code = main(["calibrate", "--probes", probes, "--model", "m",
                 "--endpoint", "http://127.0.0.1:1/v1", "--timeout", "2"])
    assert code == 2
