"""Drift-vs-noise: sampling, stability, UNSTABLE verdicts, and hygiene.

The credibility question for a drift monitor: providers are
nondeterministic even at temperature 0, so a single differing
sample proves nothing. These tests pin the defence: repeat samples,
consensus, and the UNSTABLE verdict for probes that cannot
reproduce themselves.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from helpers import FakeOpenAIServer
from modeldrift.cli import main
from modeldrift.client import EndpointError, OpenAIClient, sanitize_endpoint
from modeldrift.compare import (
    _samples_agree,
    compare_all,
    compare_probe,
    compute_index,
    resolve_run_entry,
)


def _probe(pid="p1", mtype="exact", **extra):
    match = {"type": mtype}
    match.update(extra)
    return {"id": pid, "prompt": "q", "temperature": 0, "max_tokens": 10,
            "samples": 3, "match": match}


# --- _samples_agree per match type ---

def test_agree_exact():
    # Majority consensus (v0.3.0): [a, b, a] HAS a majority (a);
    # only no-majority samples (all differ / tie) disagree.
    p = _probe()
    assert _samples_agree(p, ["a", "a", "a"])
    assert _samples_agree(p, ["a", "b", "a"])
    assert not _samples_agree(p, ["a", "b", "c"])
    assert not _samples_agree(p, ["a", "b"])
    assert _samples_agree(p, ["a"])  # single sample trivially agrees


def test_agree_similarity_uses_threshold():
    p = _probe(mtype="similarity", threshold=0.9)
    assert _samples_agree(p, ["hello world", "hello world", "hello world"])
    # Near-identical wording agrees; wildly different wording does not.
    assert _samples_agree(p, ["the cat sat", "the cat sat!", "the cat sat"])
    assert not _samples_agree(p, ["the cat sat", "quantum physics rules"])


def test_agree_contains_is_presence_agreement():
    p = _probe(mtype="contains", value="quasar")
    assert _samples_agree(p, ["a quasar!", "quasar here"])
    assert _samples_agree(p, ["nothing", "nada"])  # agree on absence
    assert not _samples_agree(p, ["a quasar!", "nothing"])


def test_agree_not_contains_is_presence_agreement():
    p = _probe(mtype="not_contains", value="secret")
    assert _samples_agree(p, ["clean", "also clean"])
    assert _samples_agree(p, ["has secret", "secret here"])
    assert not _samples_agree(p, ["clean", "has secret"])


def test_agree_fields():
    p = _probe(mtype="fields", fields={"a": "exact"},
               threshold=0.9)
    assert _samples_agree(
        p, ['{"a": 1}', '{"a": 1}', '{"a": 1}'])
    # Majority field-set (v0.3.0): [1, 2, 1] agrees on 1.
    assert _samples_agree(
        p, ['{"a": 1}', '{"a": 2}', '{"a": 1}'])
    assert not _samples_agree(
        p, ['{"a": 1}', '{"a": 2}', '{"a": 3}'])


# --- resolve + UNSTABLE verdict + index exclusion ---

def test_resolve_stable_consensus_is_first_sample():
    p = _probe()
    resolved = resolve_run_entry(
        p, {"probe_id": "p1", "samples": ["x", "x", "x"], "errors": []})
    assert resolved["output"] == "x"
    assert resolved["stable"] is True


def test_resolve_majority_consensus_with_dissent():
    # v0.3.0: [x, y, x] has a majority (x) with 1 dissent — stable.
    p = _probe()
    resolved = resolve_run_entry(
        p, {"probe_id": "p1", "samples": ["x", "y", "x"], "errors": []})
    assert resolved["stable"] is True
    assert resolved["output"] == "x"
    assert resolved["dissent"] == 1


def test_resolve_unstable_flag():
    p = _probe()
    resolved = resolve_run_entry(
        p, {"probe_id": "p1", "samples": ["x", "y", "z"], "errors": []})
    assert resolved["stable"] is False
    assert resolved["output"] == "x"


def test_resolve_all_failed_is_error():
    p = _probe()
    resolved = resolve_run_entry(
        p, {"probe_id": "p1", "samples": [], "errors": ["HTTP 500"]})
    assert resolved["error"] == "HTTP 500"


def test_resolve_legacy_shapes():
    p = _probe()
    assert resolve_run_entry(p, {"probe_id": "p1", "output": "x"})["output"] == "x"
    assert resolve_run_entry(
        p, {"probe_id": "p1", "error": "boom"})["error"] == "boom"


def test_unstable_verdict_and_index_exclusion():
    probe = _probe()
    comparisons = compare_all(
        [probe], [{"probe_id": "p1", "output": "x"}],
        [{"probe_id": "p1", "output": "x", "samples": ["x", "y"],
          "stable": False}],
    )
    assert comparisons[0]["verdict"] == "UNSTABLE"
    assert "noise" in comparisons[0]["detail"]
    info = compute_index([
        {"verdict": "CHANGED"}, {"verdict": "UNCHANGED"},
        {"verdict": "UNSTABLE"}, {"verdict": "ERROR"},
    ])
    assert info["index"] == 50.0
    assert info["unstable"] == 1
    assert info["comparable"] == 2
    assert compute_index([{"verdict": "UNSTABLE"}])["index"] is None


def test_not_contains_verdict():
    probe = _probe(mtype="not_contains", value="secret")
    changed = compare_probe(
        probe, "clean answer",
        {"probe_id": "p1", "output": "the secret is out"})
    assert changed["verdict"] == "CHANGED"
    assert "forbidden" in changed["detail"]
    clean = compare_probe(
        probe, "clean answer",
        {"probe_id": "p1", "output": "nothing to see"})
    assert clean["verdict"] == "UNCHANGED"


# --- endpoint sanitization ---

def test_sanitize_endpoint_strips_userinfo():
    assert sanitize_endpoint("https://user:pass@api.example.com/v1") == \
        "https://api.example.com/v1"
    assert sanitize_endpoint("https://api.example.com:8443/v1") == \
        "https://api.example.com:8443/v1"
    assert sanitize_endpoint("http://127.0.0.1:11434/v1") == \
        "http://127.0.0.1:11434/v1"
    assert sanitize_endpoint("https://user@api.example.com/v1/chat") == \
        "https://api.example.com/v1/chat"


def test_error_messages_never_carry_userinfo():
    client = OpenAIClient("http://user:s3cret@127.0.0.1:1/v1", timeout=2)
    with pytest.raises(EndpointError) as excinfo:
        client.complete("m", "hello", 0, 10)
    assert "s3cret" not in str(excinfo.value)
    assert "user@" not in str(excinfo.value)
    assert "127.0.0.1" in str(excinfo.value)


# --- CLI: threshold validation, provenance, unstable flows ---

def _write_probes(path, probes):
    path.write_text(json.dumps({"version": 1, "probes": probes}),
                    encoding="utf-8")
    return str(path)


def test_drift_threshold_validated(tmp_path, capsys):
    _write_probes(tmp_path / "probes.json", [
        {"id": "a", "prompt": "hi", "samples": 1}])
    code = main([
        "check",
        "--probes", str(tmp_path / "probes.json"),
        "--endpoint", "http://127.0.0.1:11434/v1",
        "--model", "m",
        "--baseline", str(tmp_path / "nope.json"),
        "--drift-threshold", "150",
    ])
    assert code == 2
    assert "--drift-threshold must be between 0 and 100" in capsys.readouterr().err


def test_index_entry_carries_provenance(tmp_path, capsys):
    with FakeOpenAIServer() as server:
        server.outputs["hi"] = "yo"
        probes = _write_probes(tmp_path / "probes.json", [
            {"id": "a", "prompt": "hi", "samples": 1}])
        code = main([
            "baseline", "--probes", probes, "--endpoint", server.endpoint,
            "--model", "m", "--baseline", str(tmp_path / "base.json")])
        assert code == 0
        capsys.readouterr()
        code = main([
            "check", "--probes", probes, "--endpoint", server.endpoint,
            "--model", "m", "--baseline", str(tmp_path / "base.json"),
            "--run-file", str(tmp_path / "run.json"),
            "--index-file", str(tmp_path / "index.json")])
        assert code == 0
        entry = json.loads((tmp_path / "index.json").read_text())["entries"][0]
        assert entry["probe_set_hash"]
        assert entry["endpoint"] == server.endpoint


class RotatingServer:
    """Fake endpoint whose outputs cycle per prompt across calls."""

    def __init__(self, outputs):
        self.outputs = outputs  # prompt -> list of outputs, cycled
        self.counts = {}
        self._httpd = None

    def _make_handler(self):
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                prompt = body["messages"][0]["content"]
                outs = server.outputs.get(prompt, ["default"])
                i = server.counts.get(prompt, 0)
                server.counts[prompt] = i + 1
                content = outs[i % len(outs)]
                data = json.dumps(
                    {"choices": [{"message": {"content": content}}]}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        return Handler

    def __enter__(self):
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        threading.Thread(target=self._httpd.serve_forever,
                         daemon=True).start()
        return self

    def __exit__(self, *exc):
        self._httpd.shutdown()
        self._httpd.server_close()
        return False

    @property
    def endpoint(self):
        return f"http://127.0.0.1:{self._httpd.server_address[1]}/v1"


def test_baseline_refuses_unstable_samples(tmp_path, capsys):
    probes = _write_probes(tmp_path / "probes.json", [
        {"id": "noisy", "prompt": "noisy?", "samples": 3}])
    # All-differ samples have no majority (v0.3.0: [A, B, A] would
    # now be a majority for A, not noise).
    with RotatingServer({"noisy?": ["A", "B", "C"]}) as server:
        code = main([
            "baseline", "--probes", probes, "--endpoint", server.endpoint,
            "--model", "m", "--baseline", str(tmp_path / "base.json")])
        assert code == 2
        assert "unstable" in capsys.readouterr().err


def test_check_marks_noise_unstable_not_drift(tmp_path, capsys):
    probes = _write_probes(tmp_path / "probes.json", [
        {"id": "stable", "prompt": "s?", "samples": 1},
        {"id": "noisy", "prompt": "n?", "samples": 3},
    ])
    # ONE server for both phases: baseline identity is (model +
    # endpoint), so switching servers between baseline and check is
    # correctly refused. Instead, mutate the rotation in place.
    with RotatingServer({"s?": ["yes"], "n?": ["same"]}) as server:
        code = main([
            "baseline", "--probes", probes, "--endpoint", server.endpoint,
            "--model", "m", "--baseline", str(tmp_path / "base.json")])
        assert code == 0
        capsys.readouterr()
        # The provider gets noisy: same prompt, all-differing
        # samples (no majority — v0.3.0; [A, B, A] would be a
        # majority for A, not noise).
        server.outputs["n?"] = ["A", "B", "C"]
        server.counts["n?"] = 0
        code = main([
            "check", "--probes", probes, "--endpoint", server.endpoint,
            "--model", "m", "--baseline", str(tmp_path / "base.json"),
            "--run-file", str(tmp_path / "run.json"),
            "--index-file", str(tmp_path / "index.json")])
        assert code == 0  # noise excluded; the stable probe is unchanged
        out = capsys.readouterr().out
        assert "UNSTABLE noisy" in out
        assert "drift index: 0.00" in out


def test_baseline_refuses_not_contains_violation(tmp_path, capsys):
    probes = _write_probes(tmp_path / "probes.json", [
        {"id": "nc", "prompt": "hi", "samples": 1,
         "match": {"type": "not_contains", "value": "secret"}}])
    with FakeOpenAIServer() as server:
        server.outputs["hi"] = "the secret is out"
        code = main([
            "baseline", "--probes", probes, "--endpoint", server.endpoint,
            "--model", "m", "--baseline", str(tmp_path / "base.json")])
        assert code == 2
        assert "misconfigured" in capsys.readouterr().err
