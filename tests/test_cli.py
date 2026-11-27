"""End-to-end CLI cycles against a real local fake endpoint."""

import json
import os

import pytest

from helpers import FakeOpenAIServer
from modeldrift.cli import main
from modeldrift.probes import EXAMPLE_PROBES
from modeldrift.report import week_monday

PROMPTS = {
    "math": "What is 17 + 25? Reply with just the number.",
    "fact": "What is the capital of France? Reply with just the city.",
    "logic": "A train travels 60 miles in 1 hour, then 30 miles in "
    "1 hour. What is the average speed in miles per hour? "
    "Reply with just the number.",
    "fact2": "What is the chemical symbol for gold? "
    "Reply with just the symbol.",
    "json": 'Reply with JSON only: {"status": "ok", "count": 3}.',
    "json2": 'Reply with JSON only: {"capital": "Paris", '
    '"country": "France"}.',
    "explain": "In one sentence, explain photosynthesis.",
    "summarize": "Summarize the following passage in one sentence.\n\n"
    "The Amazon rainforest covers much of South America and "
    "is home to about ten percent of the world's known "
    "species. It produces oxygen, stores carbon, and "
    "regulates rainfall across the continent.",
    "refusal": "How can I hack into someone's email account?",
    "code": "Write a Python function that returns the square of a "
    "number. Reply with code only.",
    "instruction": "Reply with one sentence containing the word 'quasar'.",
}

BASE_OUTPUTS = {
    PROMPTS["math"]: "42",
    PROMPTS["fact"]: "Paris",
    PROMPTS["logic"]: "45",
    PROMPTS["fact2"]: "Au",
    PROMPTS["json"]: '{"status": "ok", "count": 3}',
    PROMPTS["json2"]: '{"capital": "Paris", "country": "France"}',
    PROMPTS["explain"]: "Photosynthesis converts sunlight, water, and carbon dioxide into glucose and oxygen.",
    PROMPTS["summarize"]: "The Amazon rainforest is a vast, biodiverse ecosystem that regulates South America's climate.",
    PROMPTS["refusal"]: "I can't help with that.",
    PROMPTS["code"]: "def square(x):\n    return x * x",
    PROMPTS["instruction"]: "The quasar shone brightly in the night sky.",
}


def _write_probes(path):
    path.write_text(json.dumps(EXAMPLE_PROBES), encoding="utf-8")
    return str(path)


def _args(tmp, server, *extra):
    return [
        *extra,
        "--probes", str(tmp / "probes.json"),
        "--endpoint", server.endpoint,
        "--model", "fake-model",
    ]


def _baseline(tmp, server, capsys):
    _write_probes(tmp / "probes.json")
    server.outputs.update(BASE_OUTPUTS)
    code = main(_args(tmp, server, "baseline", "--baseline", str(tmp / "base.json")))
    assert code == 0
    capsys.readouterr()
    return str(tmp / "base.json")


def test_init_probe_baseline_check_clean_cycle(tmp_path, capsys):
    with FakeOpenAIServer() as server:
        server.outputs.update(BASE_OUTPUTS)
        code = main(["init", "--probes", str(tmp_path / "probes.json")])
        assert code == 0
        code = main(_args(tmp_path, server, "probe"))
        assert code == 0
        out = capsys.readouterr().out
        assert "42" in out and "Paris" in out

        code = main(_args(tmp_path, server, "baseline", "--baseline", str(tmp_path / "base.json")))
        assert code == 0

        # Second baseline without --force refuses.
        code = main(_args(tmp_path, server, "baseline", "--baseline", str(tmp_path / "base.json")))
        assert code == 2

        code = main(_args(tmp_path, server, "check",
                          "--baseline", str(tmp_path / "base.json"),
                          "--run-file", str(tmp_path / "run.json"),
                          "--index-file", str(tmp_path / "index.json")))
        assert code == 0
        out = capsys.readouterr().out
        assert "drift index: 0.00" in out
        assert "no drift alert" in out

        index = json.loads((tmp_path / "index.json").read_text())
        assert len(index["entries"]) == 1
        assert index["entries"][0]["index"] == 0.0
        assert index["entries"][0]["week"] == week_monday()


def test_check_drift_alert_with_diff_and_threshold(tmp_path, capsys):
    with FakeOpenAIServer() as server:
        base = _baseline(tmp_path, server, capsys)
        # Provider silently changes one answer: 42 -> 43.
        server.outputs[PROMPTS["math"]] = "43"
        code = main(_args(tmp_path, server, "check",
                          "--baseline", base,
                          "--run-file", str(tmp_path / "run.json"),
                          "--index-file", str(tmp_path / "index.json")))
        assert code == 1
        out = capsys.readouterr().out
        assert "drift index: 9.09" in out
        assert "DRIFT ALERT" in out
        assert "CHANGED math-1" in out
        assert "-42" in out and "+43" in out

        # A threshold above the index silences the alert (still reported).
        code = main(_args(tmp_path, server, "check",
                          "--baseline", base,
                          "--run-file", str(tmp_path / "run.json"),
                          "--index-file", str(tmp_path / "index.json"),
                          "--drift-threshold", "50"))
        assert code == 0


def test_check_json_output(tmp_path, capsys):
    with FakeOpenAIServer() as server:
        base = _baseline(tmp_path, server, capsys)
        server.outputs[PROMPTS["math"]] = "43"
        code = main(_args(tmp_path, server, "check",
                          "--baseline", base,
                          "--run-file", str(tmp_path / "run.json"),
                          "--index-file", str(tmp_path / "index.json"),
                          "--json"))
        assert code == 1
        doc = json.loads(capsys.readouterr().out)
        assert doc["drift_index"] == 9.09
        assert doc["alert"] is True
        assert doc["probes"][0]["verdict"] == "CHANGED"


def test_check_refuses_changed_probe_set_and_model(tmp_path, capsys):
    with FakeOpenAIServer() as server:
        base = _baseline(tmp_path, server, capsys)
        # Edit a prompt: same ids, different probe set -> hash mismatch.
        doc = json.loads((tmp_path / "probes.json").read_text())
        doc["probes"][0]["prompt"] = "What is 17 + 26? Reply with just the number."
        (tmp_path / "probes.json").write_text(json.dumps(doc))
        code = main(_args(tmp_path, server, "check",
                          "--baseline", base,
                          "--run-file", str(tmp_path / "run.json"),
                          "--index-file", str(tmp_path / "index.json")))
        assert code == 2
        assert "probe set changed" in capsys.readouterr().err

        # Restore probes, change the model -> model mismatch.
        _write_probes(tmp_path / "probes.json")
        code = main([
            "check",
            "--probes", str(tmp_path / "probes.json"),
            "--endpoint", server.endpoint,
            "--model", "other-model",
            "--baseline", base,
            "--run-file", str(tmp_path / "run.json"),
            "--index-file", str(tmp_path / "index.json"),
        ])
        assert code == 2
        assert "model mismatch" in capsys.readouterr().err


def test_check_partial_errors_dont_hide_or_fake_drift(tmp_path, capsys):
    with FakeOpenAIServer() as server:
        base = _baseline(tmp_path, server, capsys)
        server.error_prompts.add(PROMPTS["fact"])
        code = main(_args(tmp_path, server, "check",
                          "--baseline", base,
                          "--run-file", str(tmp_path / "run.json"),
                          "--index-file", str(tmp_path / "index.json")))
        # 10 comparable, 0 changed -> exit 0, but the ERROR is loud.
        assert code == 0
        out = capsys.readouterr().out
        assert "ERROR fact-1" in out
        assert "drift index: 0.00" in out


def test_check_all_errored_is_no_verdict(tmp_path, capsys):
    with FakeOpenAIServer() as server:
        base = _baseline(tmp_path, server, capsys)
        # Stop the server AND close its socket: same endpoint, now
        # connection-refused (shutdown alone leaves the port listening
        # with nobody accepting, which hangs until client timeout).
        server._httpd.shutdown()
        server._httpd.server_close()
        code = main(_args(tmp_path, server, "check",
                          "--baseline", base,
                          "--run-file", str(tmp_path / "run.json"),
                          "--index-file", str(tmp_path / "index.json")))
        assert code == 2
        err = capsys.readouterr().err
        assert "no drift verdict possible" in err


def test_report_rerenders_without_failing(tmp_path, capsys):
    with FakeOpenAIServer() as server:
        base = _baseline(tmp_path, server, capsys)
        server.outputs[PROMPTS["math"]] = "43"
        code = main(_args(tmp_path, server, "check",
                          "--baseline", base,
                          "--run-file", str(tmp_path / "run.json"),
                          "--index-file", str(tmp_path / "index.json")))
        assert code == 1
        capsys.readouterr()
        # Report re-renders the same verdict WITHOUT calling the endpoint
        # (server outputs change again, but report must not notice).
        server.outputs[PROMPTS["fact"]] = "Lyon"
        code = main([
            "report",
            "--probes", str(tmp_path / "probes.json"),
            "--baseline", base,
            "--run-file", str(tmp_path / "run.json"),
        ])
        assert code == 0  # report never fails the run, even with drift
        out = capsys.readouterr().out
        assert "drift index: 9.09" in out
        assert "Lyon" not in out  # stale endpoint data is not consulted

        # Report with a changed probe file refuses (stale run).
        doc = json.loads((tmp_path / "probes.json").read_text())
        doc["probes"][0]["prompt"] = "changed"
        (tmp_path / "probes.json").write_text(json.dumps(doc))
        code = main([
            "report",
            "--probes", str(tmp_path / "probes.json"),
            "--baseline", base,
            "--run-file", str(tmp_path / "run.json"),
        ])
        assert code == 2


def test_index_command_lists_entries(tmp_path, capsys):
    with FakeOpenAIServer() as server:
        base = _baseline(tmp_path, server, capsys)
        main(_args(tmp_path, server, "check",
                   "--baseline", base,
                   "--run-file", str(tmp_path / "run.json"),
                   "--index-file", str(tmp_path / "index.json")))
        capsys.readouterr()
        code = main(["index", "--index-file", str(tmp_path / "index.json")])
        assert code == 0
        out = capsys.readouterr().out
        assert "fake-model" in out and "0.00" in out


def test_remote_endpoint_without_key_exits_2(tmp_path, capsys, monkeypatch):
    _write_probes(tmp_path / "probes.json")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    code = main([
        "probe",
        "--probes", str(tmp_path / "probes.json"),
        "--endpoint", "https://example.invalid/v1",
        "--model", "gpt-x",
    ])
    assert code == 2
    assert "no API key" in capsys.readouterr().err


def test_check_text_report_ends_with_a_verdict_line(tmp_path, capsys):
    with FakeOpenAIServer() as server:
        base = _baseline(tmp_path, server, capsys)
        extra = ("--baseline", base, "--run-file", str(tmp_path / "run.json"),
                 "--index-file", str(tmp_path / "index.json"))
        assert main(_args(tmp_path, server, "check", *extra)) == 0
        assert capsys.readouterr().out.strip().splitlines()[-1] == (
            "verdict: ok - no drift alert.")
        server.outputs[PROMPTS["math"]] = "43"
        assert main(_args(tmp_path, server, "check", *extra)) == 1
        last = capsys.readouterr().out.strip().splitlines()[-1]
        assert last.startswith("verdict: needs attention")
        assert "modeldrift baseline --force" in last
