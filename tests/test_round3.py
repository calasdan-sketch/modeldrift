"""Round 3: calibrate noise profile, length-shift warning, markdown report."""

import json
from pathlib import Path

import pytest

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
    rotating = next(line for line in lines if "rotating" in line)
    steady = next(line for line in lines if "steady" in line)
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


# --- M2: length-shift warning ---

SHORT = "Paris is the capital of France."
LONG = SHORT + " It is also its largest city and home to the Louvre."


def _length_cycle(tmp_path, server, capsys, *extra):
    probes = _write_probes(tmp_path / "probes.json", [
        {"id": "verbose", "prompt": "v?", "samples": 1,
         "match": {"type": "similarity", "threshold": 0.5}},
        {"id": "steady", "prompt": "s?", "samples": 1}])
    server.outputs.update({"v?": SHORT, "s?": "yes"})
    common = ["--probes", probes, "--endpoint", server.endpoint,
              "--model", "m", "--baseline", str(tmp_path / "base.json")]
    assert main(["baseline", *common]) == 0
    capsys.readouterr()
    server.outputs["v?"] = LONG
    code = main(["check", *common, "--run-file", str(tmp_path / "run.json"),
                 "--index-file", str(tmp_path / "index.json"), *extra])
    return code, capsys.readouterr()


def test_length_shift_warns_without_changing_verdict(tmp_path, capsys):
    from helpers import FakeOpenAIServer
    with FakeOpenAIServer() as server:
        code, captured = _length_cycle(tmp_path, server, capsys)
    assert code == 0
    assert "drift index: 0.00" in captured.out
    assert (f"WARNING length shift verbose: {len(SHORT)} -> {len(LONG)} "
            "chars (informational, not drift)") in captured.err
    assert "length shift steady" not in captured.err
    entry = json.loads((tmp_path / "index.json").read_text())["entries"][0]
    assert entry["index"] == 0.0


def test_length_shift_in_json(tmp_path, capsys):
    from helpers import FakeOpenAIServer
    with FakeOpenAIServer() as server:
        code, captured = _length_cycle(tmp_path, server, capsys, "--json")
    assert code == 0
    doc = json.loads(captured.out)
    assert doc["drift_index"] == 0.0
    assert doc["length_warnings"] == [{
        "probe_id": "verbose", "baseline_chars": len(SHORT),
        "current_chars": len(LONG)}]


# --- M3: markdown report + GitHub Actions example ---

GOLDEN = Path(__file__).parent / "golden" / "check_42_43.md"
EXAMPLE = Path(__file__).parent.parent / "examples" / "github-actions-weekly.yml"


def test_markdown_report_golden_42_43(tmp_path, capsys):
    from helpers import FakeOpenAIServer
    from test_cli import PROMPTS, _args, _baseline
    with FakeOpenAIServer() as server:
        base = _baseline(tmp_path, server, capsys)
        server.outputs[PROMPTS["math"]] = "43"
        run = ["--baseline", base, "--run-file", str(tmp_path / "run.json")]
        code = main(_args(tmp_path, server, "check", *run,
                          "--index-file", str(tmp_path / "index.json"),
                          "--format", "markdown"))
        assert code == 1
        checked = capsys.readouterr().out
        code = main(["report", "--probes", str(tmp_path / "probes.json"),
                     *run, "--format", "markdown"])
        assert code == 0
        reported = capsys.readouterr().out
        endpoint = server.endpoint
    assert checked == reported
    golden = GOLDEN.read_text(encoding="utf-8")
    assert reported.replace(endpoint, "ENDPOINT") == golden


def test_github_actions_example_is_valid_yaml():
    yaml = pytest.importorskip("yaml")
    text = EXAMPLE.read_text(encoding="utf-8")
    doc = yaml.safe_load(text)
    assert "jobs" in doc
    assert "report --format markdown >> \"$GITHUB_STEP_SUMMARY\"" in text
    assert "secrets.OPENAI_API_KEY" in text
