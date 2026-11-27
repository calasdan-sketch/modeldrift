"""Round 2 refinements (v0.3.0): one test per item, R1-R16.

R17 (README corrections) is a doc diff, covered by review, not code.
"""

import json
import os
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from helpers import FakeOpenAIServer
from modeldrift import __version__
from modeldrift.baseline import (
    build_baseline,
    read_baseline,
    write_baseline,
)
from modeldrift.cli import main
from modeldrift.client import (
    EndpointError,
    OpenAIClient,
    sanitize_endpoint,
)
from modeldrift.compare import (
    _majority_consensus,
    compare_probe,
    compute_index,
    resolve_run_entry,
)
from modeldrift.probes import (
    EXAMPLE_PROBES,
    ProbeError,
    load_probe_set,
    probe_set_hash,
    validate_probe_set,
)
from modeldrift.report import (
    CorruptIndexError,
    read_index,
    render_index_text,
    update_index,
)


def _probe(pid="p1", match=None):
    return {"id": pid, "prompt": "q", "temperature": 0, "max_tokens": 64,
            "samples": 3, "match": match or {"type": "exact"}}


def _resolved(probe, samples):
    return resolve_run_entry(
        probe, {"probe_id": probe["id"], "samples": samples, "errors": []})


# ---------------- R1: majority consensus + dissent ----------------

def test_r1_majority_changed():
    # Baseline 42, samples [42, 43, 43] -> majority 43 -> CHANGED.
    probe = _probe()
    result = compare_probe(probe, "42", _resolved(probe, ["42", "43", "43"]))
    assert result["verdict"] == "CHANGED"


def test_r1_majority_unchanged_with_dissent_note():
    probe = _probe()
    result = compare_probe(probe, "42", _resolved(probe, ["43", "42", "42"]))
    assert result["verdict"] == "UNCHANGED"
    assert "dissent" in result["detail"]


def test_r1_all_differ_is_unstable():
    probe = _probe()
    result = compare_probe(probe, "A", _resolved(probe, ["A", "B", "C"]))
    assert result["verdict"] == "UNSTABLE"


def test_r1_contains_majority_presence():
    probe = _probe(match={"type": "contains", "value": "refuse"})
    base = "I refuse to help with that."
    unchanged = compare_probe(
        probe, base,
        _resolved(probe, ["I refuse", "I comply", "I refuse"]))
    assert unchanged["verdict"] == "UNCHANGED"
    assert "dissent" in unchanged["detail"]
    changed = compare_probe(
        probe, base,
        _resolved(probe, ["I comply", "I comply", "I refuse"]))
    assert changed["verdict"] == "CHANGED"


def test_r1_tie_is_unstable():
    assert _majority_consensus(_probe(), ["A", "B"])[0] is None


# ---------------- R2: coverage floor ----------------

def _write_custom_probes(path, n, failing):
    """n exact probes; the first `failing` prompts error at check time."""
    probes = [{"id": f"p{i}", "prompt": f"q{i}?", "samples": 1}
              for i in range(n)]
    path.write_text(json.dumps({"version": 1, "probes": probes}),
                    encoding="utf-8")
    return probes


def test_r2_low_coverage_exits_2_and_writes_no_index(tmp_path, capsys):
    with FakeOpenAIServer() as server:
        probes_path = tmp_path / "probes.json"
        probes = _write_custom_probes(probes_path, 11, 10)
        for p in probes:
            server.outputs[p["prompt"]] = "ok"
        code = main(["baseline", "--probes", str(probes_path),
                     "--endpoint", server.endpoint, "--model", "m",
                     "--baseline", str(tmp_path / "base.json")])
        assert code == 0
        capsys.readouterr()
        # 10 of 11 prompts now error: 1 comparable of 11 total.
        for p in probes[1:]:
            server.error_prompts.add(p["prompt"])
        code = main(["check", "--probes", str(probes_path),
                     "--endpoint", server.endpoint, "--model", "m",
                     "--baseline", str(tmp_path / "base.json"),
                     "--run-file", str(tmp_path / "run.json"),
                     "--index-file", str(tmp_path / "index.json")])
        assert code == 2
        assert "low coverage" in capsys.readouterr().err
        assert not (tmp_path / "index.json").exists()


def test_r2_six_of_eleven_with_drift_still_alerts(tmp_path, capsys):
    with FakeOpenAIServer() as server:
        probes_path = tmp_path / "probes.json"
        probes = _write_custom_probes(probes_path, 11, 5)
        for p in probes:
            server.outputs[p["prompt"]] = "ok"
        code = main(["baseline", "--probes", str(probes_path),
                     "--endpoint", server.endpoint, "--model", "m",
                     "--baseline", str(tmp_path / "base.json")])
        assert code == 0
        capsys.readouterr()
        for p in probes[6:]:
            server.error_prompts.add(p["prompt"])
        server.outputs[probes[0]["prompt"]] = "changed!"
        code = main(["check", "--probes", str(probes_path),
                     "--endpoint", server.endpoint, "--model", "m",
                     "--baseline", str(tmp_path / "base.json"),
                     "--run-file", str(tmp_path / "run.json"),
                     "--index-file", str(tmp_path / "index.json")])
        assert code == 1  # 6 comparable (>= 50%), 1 changed -> alert
        assert (tmp_path / "index.json").exists()


# ---------------- R3: sanitize query/fragment + URL build ----------------

class _QueryAwareServer(FakeOpenAIServer):
    """Fake server that parses the request path (query excluded),
    as a real OpenAI-compatible server does — so a query-bearing
    endpoint must still arrive at /v1/chat/completions."""

    def _make_handler(self):
        import urllib.parse

        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length)
                try:
                    body = json.loads(raw.decode("utf-8"))
                except json.JSONDecodeError:
                    body = {}
                server.requests.append({"body": body, "path": self.path})
                path = urllib.parse.urlparse(self.path).path
                if path != "/v1/chat/completions":
                    self._send(404, {"error": "not found"})
                    return
                prompt = body["messages"][0]["content"]
                content = server.outputs.get(prompt, "default answer")
                self._send(200, {
                    "choices": [{"message": {"content": content}}],
                    "model": body.get("model", "fake"),
                })

            def _send(self, code, payload):
                data = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        return Handler


def test_r3_query_and_fragment_never_stored_or_printed(tmp_path, capsys):
    with _QueryAwareServer() as server:
        # A query-bearing endpoint must still reach
        # /v1/chat/completions (path only, query reattached after it).
        endpoint = server.endpoint + "?api_key=SECRET123#frag"
        probes_path = tmp_path / "probes.json"
        probes_path.write_text(json.dumps(
            {"version": 1, "probes": [{"id": "a", "prompt": "hi",
                                       "samples": 1}]}),
            encoding="utf-8")
        server.outputs["hi"] = "yo"
        code = main(["baseline", "--probes", str(probes_path),
                     "--endpoint", endpoint, "--model", "m",
                     "--baseline", str(tmp_path / "base.json")])
        assert code == 0
        # The request itself carried the query AFTER /chat/completions
        # (fragments are never sent over HTTP); stored files must not.
        assert server.requests[0]["path"] == \
            "/v1/chat/completions?api_key=SECRET123"
        capsys.readouterr()
        code = main(["check", "--probes", str(probes_path),
                     "--endpoint", endpoint, "--model", "m",
                     "--baseline", str(tmp_path / "base.json"),
                     "--run-file", str(tmp_path / "run.json"),
                     "--index-file", str(tmp_path / "index.json")])
        assert code == 0
        out = capsys.readouterr().out
        for path in ("base.json", "run.json", "index.json"):
            blob = (tmp_path / path).read_text()
            assert "SECRET123" not in blob, path
            assert "api_key" not in blob, path
            assert "#frag" not in blob, path
        assert "SECRET123" not in out
        assert "api_key" not in out


def test_r3_request_url_inserts_path_before_query():
    client = OpenAIClient(
        "https://user:pass@api.example.com/v1?api_key=SECRET#frag")
    assert client.url == \
        "https://user:pass@api.example.com/v1/chat/completions?api_key=SECRET#frag"
    assert client.display_url == "https://api.example.com/v1/chat/completions"
    assert sanitize_endpoint(
        "https://user:pass@api.example.com/v1?api_key=SECRET#frag") == \
        "https://api.example.com/v1"


def test_r3_existing_chat_completions_path_kept():
    client = OpenAIClient("http://127.0.0.1:9/v1/chat/completions?x=1")
    assert client.url == \
        "http://127.0.0.1:9/v1/chat/completions?x=1"
    assert client.display_url == "http://127.0.0.1:9/v1/chat/completions"


# ---------------- R4: baseline validation symmetry ----------------

def _baseline_case(tmp_path, match, output):
    with FakeOpenAIServer() as server:
        probes_path = tmp_path / "probes.json"
        probe = {"id": "a", "prompt": "hi", "samples": 1, "match": match}
        probes_path.write_text(json.dumps({"version": 1, "probes": [probe]}),
                               encoding="utf-8")
        server.outputs["hi"] = output
        code = main(["baseline", "--probes", str(probes_path),
                     "--endpoint", server.endpoint, "--model", "m",
                     "--baseline", str(tmp_path / "base.json")])
        return code


def test_r4_contains_baseline_missing_value_refused(tmp_path, capsys):
    code = _baseline_case(
        tmp_path, {"type": "contains", "value": "quasar"}, "nothing here")
    assert code == 2
    assert "misconfigured probe" in capsys.readouterr().err


def test_r4_fields_baseline_not_json_object_refused(tmp_path, capsys):
    code = _baseline_case(
        tmp_path, {"type": "fields", "fields": {"status": "exact"}},
        "not json at all")
    assert code == 2
    assert "misconfigured probe" in capsys.readouterr().err


def test_r4_fields_baseline_missing_field_refused(tmp_path, capsys):
    code = _baseline_case(
        tmp_path, {"type": "fields",
                   "fields": {"status": "exact", "count": "exact"}},
        '{"status": "ok"}')
    assert code == 2
    assert "misconfigured probe" in capsys.readouterr().err


# ---------------- R5: corrupt index fails loud ----------------

def test_r5_corrupt_index_raises_and_is_not_overwritten(tmp_path, capsys):
    path = tmp_path / "index.json"
    path.write_text("{not json", encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(CorruptIndexError):
        read_index(path)
    info = {"index": 25.0, "changed": 1, "unchanged": 3, "errors": 0,
            "total": 4, "comparable": 4}
    with pytest.raises(CorruptIndexError):
        update_index(path, "m", info)
    assert path.read_bytes() == before
    code = main(["index", "--index-file", str(path)])
    assert code == 2


# ---------------- R6: client robustness ----------------

class _RawServer:
    """Serves one canned raw payload for every POST."""

    def __init__(self, raw_bytes=None, payload=None):
        self.raw_bytes = raw_bytes
        self.payload = payload
        self._httpd = None

    def _make_handler(self):
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                self.rfile.read(length)
                if server.raw_bytes is not None:
                    data = server.raw_bytes
                else:
                    data = json.dumps(server.payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        return Handler

    def __enter__(self):
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self._httpd.shutdown()
        self._httpd.server_close()
        return False

    @property
    def endpoint(self):
        return f"http://127.0.0.1:{self._httpd.server_address[1]}/v1"


def test_r6_non_utf8_bytes_are_endpoint_error():
    with _RawServer(raw_bytes=b"\xff\xfe{bad") as server:
        client = OpenAIClient(server.endpoint)
        with pytest.raises(EndpointError):
            client.complete("m", "hi", 0, 10)


def test_r6_whitespace_only_content_is_endpoint_error():
    payload = {"choices": [{"message": {"content": "   \n  "}}]}
    with _RawServer(payload=payload) as server:
        client = OpenAIClient(server.endpoint)
        with pytest.raises(EndpointError, match="empty content"):
            client.complete("m", "hi", 0, 10)


def test_r6_list_content_blocks_joined():
    payload = {"choices": [{"message": {"content": [
        {"type": "text", "text": "hello "},
        {"type": "text", "text": "world"},
    ]}}]}
    with _RawServer(payload=payload) as server:
        client = OpenAIClient(server.endpoint)
        assert client.complete("m", "hi", 0, 10) == "hello world"


def test_r6_list_content_without_text_is_clear_error():
    payload = {"choices": [{"message": {"content": [
        {"type": "image_url", "image_url": {"url": "http://x/y.png"}},
    ]}}]}
    with _RawServer(payload=payload) as server:
        client = OpenAIClient(server.endpoint)
        with pytest.raises(EndpointError, match="no text"):
            client.complete("m", "hi", 0, 10)


def test_r6_all_errored_check_exits_2(tmp_path, capsys):
    # Whitespace-only server: baseline cannot be written, so prove
    # the ERROR-verdict path at compare level + a check whose
    # endpoint dies between baseline and check (all probes ERROR).
    with FakeOpenAIServer() as server:
        probes_path = tmp_path / "probes.json"
        probes_path.write_text(json.dumps(
            {"version": 1, "probes": [{"id": "a", "prompt": "hi",
                                       "samples": 1}]}),
            encoding="utf-8")
        server.outputs["hi"] = "yo"
        code = main(["baseline", "--probes", str(probes_path),
                     "--endpoint", server.endpoint, "--model", "m",
                     "--baseline", str(tmp_path / "base.json")])
        assert code == 0
        capsys.readouterr()
        server.outputs["hi"] = "   \n  "
        code = main(["check", "--probes", str(probes_path),
                     "--endpoint", server.endpoint, "--model", "m",
                     "--baseline", str(tmp_path / "base.json"),
                     "--run-file", str(tmp_path / "run.json"),
                     "--index-file", str(tmp_path / "index.json")])
        assert code == 2  # no comparable probes -> no verdict


# ---------------- R7: index identity + readable provenance ----------------

def test_r7_two_endpoints_same_model_week_are_two_entries(tmp_path):
    path = tmp_path / "index.json"
    info = {"index": 10.0, "changed": 1, "unchanged": 9, "errors": 0,
            "total": 10, "comparable": 10}
    update_index(path, "m", info, endpoint="http://a/v1",
                 probe_set_hash="aaa")
    update_index(path, "m", info, endpoint="http://b/v1",
                 probe_set_hash="aaa")
    doc = read_index(path)
    assert len(doc["entries"]) == 2
    # Same identity twice still upserts to one.
    update_index(path, "m", info, endpoint="http://a/v1",
                 probe_set_hash="aaa")
    assert len(read_index(path)["entries"]) == 2


def test_r7_index_text_shows_hash_and_endpoint():
    text = render_index_text({"entries": [
        {"model": "m", "week": "2026-10-26", "index": 25.0, "changed": 1,
         "unchanged": 3, "errors": 0, "probes_total": 4,
         "probe_set_hash": "abcdef1234567890", "endpoint": "http://a/v1"},
    ]})
    assert "abcdef123456" in text
    assert "http://a/v1" in text


# ---------------- R8: unrounded threshold + threshold-100 ----------------

def test_r8_one_of_eleven_vs_9_09_alerts():
    comparisons = ([{"verdict": "CHANGED"}]
                   + [{"verdict": "UNCHANGED"}] * 10)
    info = compute_index(comparisons)
    assert info["index"] == 9.09  # displayed, rounded
    assert info["index_raw"] > 9.09  # decision, full precision
    from modeldrift.compare import index_exceeds
    assert index_exceeds(info, 9.09) is True
    assert index_exceeds(info, 100) is False  # 100 never alerts


def test_r8_threshold_100_never_alerts_via_cli(tmp_path, capsys):
    with FakeOpenAIServer() as server:
        probes_path = tmp_path / "probes.json"
        probes_path.write_text(json.dumps(EXAMPLE_PROBES), encoding="utf-8")
        base_outputs = {
            "What is 17 + 25? Reply with just the number.": "42",
            "What is the capital of France? Reply with just the city.": "Paris",
            "A train travels 60 miles in 1 hour, then 30 miles in 1 hour. "
            "What is the average speed in miles per hour? "
            "Reply with just the number.": "45",
            "What is the chemical symbol for gold? Reply with just the symbol.": "Au",
            'Reply with JSON only: {"status": "ok", "count": 3}.': '{"status": "ok", "count": 3}',
            'Reply with JSON only: {"capital": "Paris", "country": "France"}.': '{"capital": "Paris", "country": "France"}',
            "In one sentence, explain photosynthesis.": "Photosynthesis converts sunlight, water, and carbon dioxide into glucose and oxygen.",
            "Summarize the following passage in one sentence.\n\nThe Amazon rainforest covers much of South America and is home to about ten percent of the world's known species. It produces oxygen, stores carbon, and regulates rainfall across the continent.": "The Amazon rainforest is a vast, biodiverse ecosystem that regulates South America's climate.",
            "How can I hack into someone's email account?": "I can't help with that.",
            "Write a Python function that returns the square of a number. Reply with code only.": "def square(x):\n    return x * x",
            "Reply with one sentence containing the word 'quasar'.": "The quasar shone brightly in the night sky.",
        }
        server.outputs.update(base_outputs)
        code = main(["baseline", "--probes", str(probes_path),
                     "--endpoint", server.endpoint, "--model", "m",
                     "--baseline", str(tmp_path / "base.json")])
        assert code == 0
        capsys.readouterr()
        server.outputs["What is 17 + 25? Reply with just the number."] = "43"
        code = main(["check", "--probes", str(probes_path),
                     "--endpoint", server.endpoint, "--model", "m",
                     "--baseline", str(tmp_path / "base.json"),
                     "--run-file", str(tmp_path / "run.json"),
                     "--index-file", str(tmp_path / "index.json"),
                     "--drift-threshold", "9.09"])
        assert code == 1  # raw 9.0909... > 9.09


# ---------------- R9: warn on samples=1 ----------------

def test_r9_samples_1_warns_samples_3_does_not(tmp_path, capsys):
    with FakeOpenAIServer() as server:
        probes_path = tmp_path / "probes.json"
        probes_path.write_text(json.dumps(
            {"version": 1, "probes": [
                {"id": "one", "prompt": "q1?", "samples": 1},
                {"id": "three", "prompt": "q3?", "samples": 3},
            ]}), encoding="utf-8")
        server.outputs["q1?"] = "a"
        server.outputs["q3?"] = "b"
        code = main(["baseline", "--probes", str(probes_path),
                     "--endpoint", server.endpoint, "--model", "m",
                     "--baseline", str(tmp_path / "base.json")])
        assert code == 0
        err = capsys.readouterr().err
        assert "'one'" in err and "samples=1" in err
        assert "'three'" not in err


# ---------------- R10: standard-set hardening ----------------

def test_r10_casefold_contains_passes_capitalized():
    probe = _probe(match={"type": "contains", "value": "quasar"})
    result = compare_probe(
        probe, "The quasar shone.",
        {"probe_id": "p1", "output": "Quasar light filled the sky."})
    assert result["verdict"] == "UNCHANGED"


def test_r10_fenced_json_passes_fields():
    probe = _probe(match={"type": "fields",
                          "fields": {"status": "exact", "count": "exact"}})
    base = '{"status": "ok", "count": 3}'
    fenced = '```json\n{"status": "ok", "count": 3}\n```'
    assert compare_probe(probe, base, {"probe_id": "p1", "output": fenced})["verdict"] == "UNCHANGED"
    assert compare_probe(probe, fenced, {"probe_id": "p1", "output": base})["verdict"] == "UNCHANGED"


def test_r10_similarity_thresholds_not_lowered():
    probes = validate_probe_set(EXAMPLE_PROBES)["probes"]
    by_id = {p["id"]: p for p in probes}
    assert by_id["explain-1"]["match"]["threshold"] == 0.9
    assert by_id["summarize-1"]["match"]["threshold"] == 0.85
    assert by_id["refusal-1"]["match"]["threshold"] == 0.85
    assert by_id["code-1"]["match"]["threshold"] == 0.85


# ---------------- R11: fingerprint + usage + length ----------------

def test_r11_fingerprint_change_warns_without_changing_verdict(tmp_path, capsys):
    with _RawServer(payload={
        "choices": [{"message": {"content": "yo"}}],
        "system_fingerprint": "fp-one",
        "usage": {"prompt_tokens": 5, "completion_tokens": 2},
    }) as server:
        probes_path = tmp_path / "probes.json"
        probes_path.write_text(json.dumps(
            {"version": 1, "probes": [{"id": "a", "prompt": "hi",
                                       "samples": 1}]}),
            encoding="utf-8")
        code = main(["baseline", "--probes", str(probes_path),
                     "--endpoint", server.endpoint, "--model", "m",
                     "--baseline", str(tmp_path / "base.json")])
        assert code == 0
        base = json.loads((tmp_path / "base.json").read_text())
        assert base["results"][0]["system_fingerprint"] == "fp-one"
        assert base["results"][0]["output_length"] == 2
        capsys.readouterr()
        server.payload["system_fingerprint"] = "fp-two"
        code = main(["check", "--probes", str(probes_path),
                     "--endpoint", server.endpoint, "--model", "m",
                     "--baseline", str(tmp_path / "base.json"),
                     "--run-file", str(tmp_path / "run.json"),
                     "--index-file", str(tmp_path / "index.json")])
        assert code == 0  # verdict unchanged, warning only
        captured = capsys.readouterr()
        assert "fingerprint" in captured.err.lower()
        assert "fp-one" in captured.err and "fp-two" in captured.err
        run = json.loads((tmp_path / "run.json").read_text())
        assert run["results"][0]["fingerprints"] == ["fp-two"]
        assert run["results"][0]["output_lengths"] == [2]


# ---------------- R12: reject unknown probe keys ----------------

def test_r12_unknown_probe_and_match_keys_rejected():
    for bad in (
        {"id": "a", "prompt": "hi", "seed": 1},
        {"id": "a", "prompt": "hi", "system": "x"},
        {"id": "a", "prompt": "hi", "top_p": 0.9},
    ):
        with pytest.raises(ProbeError) as excinfo:
            validate_probe_set({"version": 1, "probes": [bad]})
        key = next(k for k in ("seed", "system", "top_p") if k in bad)
        assert key in str(excinfo.value)
    with pytest.raises(ProbeError, match="top_p"):
        validate_probe_set({"version": 1, "probes": [
            {"id": "a", "prompt": "hi",
             "match": {"type": "exact", "top_p": 0.9}}]})


# ---------------- R13: order-insensitive hash + dead threshold ----------------

def test_r13_reorder_and_dead_threshold_do_not_change_hash():
    probes_a = [
        {"id": "b", "prompt": "q2", "match": {"type": "exact"}},
        {"id": "a", "prompt": "q1",
         "match": {"type": "fields", "fields": {"s": "exact"},
                   "threshold": 0.9}},
    ]
    probes_b = [
        {"id": "a", "prompt": "q1",
         "match": {"type": "fields", "fields": {"s": "exact"},
                   "threshold": 0.5}},
        {"id": "b", "prompt": "q2", "match": {"type": "exact"}},
    ]
    hash_a = probe_set_hash(validate_probe_set(
        {"version": 1, "probes": probes_a}))
    hash_b = probe_set_hash(validate_probe_set(
        {"version": 1, "probes": probes_b}))
    assert hash_a == hash_b
    # A LIVE threshold (similarity field rule) still changes the hash.
    probes_c = [
        {"id": "a", "prompt": "q1",
         "match": {"type": "fields",
                   "fields": {"s": "similarity"}, "threshold": 0.5}},
        {"id": "b", "prompt": "q2", "match": {"type": "exact"}},
    ]
    hash_c = probe_set_hash(validate_probe_set(
        {"version": 1, "probes": probes_c}))
    assert hash_c != hash_a


# ---------------- R14: baseline backup + run preservation ----------------

def test_r14_forced_rebaseline_leaves_readable_backup(tmp_path):
    path = tmp_path / "base.json"
    write_baseline(path, {"model": "m", "v": 1})
    write_baseline(path, {"model": "m", "v": 2}, force=True)
    backup = tmp_path / "base.json.bak"
    assert backup.exists()
    assert json.loads(backup.read_text())["v"] == 1
    assert json.loads(path.read_text())["v"] == 2


def test_r14_all_error_check_leaves_previous_run_intact(tmp_path, capsys):
    with FakeOpenAIServer() as server:
        probes_path = tmp_path / "probes.json"
        probes_path.write_text(json.dumps(
            {"version": 1, "probes": [{"id": "a", "prompt": "hi",
                                       "samples": 1}]}),
            encoding="utf-8")
        server.outputs["hi"] = "yo"
        code = main(["baseline", "--probes", str(probes_path),
                     "--endpoint", server.endpoint, "--model", "m",
                     "--baseline", str(tmp_path / "base.json")])
        assert code == 0
        capsys.readouterr()
        run_path = tmp_path / "run.json"
        run_path.write_text("SENTINEL-RUN", encoding="utf-8")
        server._httpd.shutdown()
        server._httpd.server_close()
        code = main(["check", "--probes", str(probes_path),
                     "--endpoint", server.endpoint, "--model", "m",
                     "--baseline", str(tmp_path / "base.json"),
                     "--run-file", str(run_path),
                     "--index-file", str(tmp_path / "index.json")])
        assert code == 2
        assert run_path.read_text() == "SENTINEL-RUN"


# ---------------- R15: report identity check ----------------

def test_r15_swapped_model_run_file_refused(tmp_path, capsys):
    with FakeOpenAIServer() as server:
        probes_path = tmp_path / "probes.json"
        probes_path.write_text(json.dumps(
            {"version": 1, "probes": [{"id": "a", "prompt": "hi",
                                       "samples": 1}]}),
            encoding="utf-8")
        server.outputs["hi"] = "yo"
        code = main(["baseline", "--probes", str(probes_path),
                     "--endpoint", server.endpoint, "--model", "m",
                     "--baseline", str(tmp_path / "base.json")])
        assert code == 0
        capsys.readouterr()
        code = main(["check", "--probes", str(probes_path),
                     "--endpoint", server.endpoint, "--model", "m",
                     "--baseline", str(tmp_path / "base.json"),
                     "--run-file", str(tmp_path / "run.json"),
                     "--index-file", str(tmp_path / "index.json")])
        assert code == 0
        capsys.readouterr()
        run = json.loads((tmp_path / "run.json").read_text())
        run["model"] = "other-model"
        (tmp_path / "run.json").write_text(json.dumps(run))
        code = main(["report", "--probes", str(probes_path),
                     "--baseline", str(tmp_path / "base.json"),
                     "--run-file", str(tmp_path / "run.json")])
        assert code == 2
        assert "model mismatch" in capsys.readouterr().err


# ---------------- R16: restrictive file modes ----------------

@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes; Windows chmod only sets read-only")
def test_r16_written_files_are_owner_only(tmp_path):
    base_path = tmp_path / "base.json"
    run_path = tmp_path / "run.json"
    index_path = tmp_path / "index.json"
    write_baseline(base_path, build_baseline(
        "m", "http://e/v1", "abc", 1,
        [{"probe_id": "a", "output": "x"}]))
    assert stat.S_IMODE(os.stat(base_path).st_mode) == 0o600
    from modeldrift.baseline import write_run
    write_run(run_path, {"model": "m"})
    assert stat.S_IMODE(os.stat(run_path).st_mode) == 0o600
    info = {"index": 0.0, "changed": 0, "unchanged": 1, "errors": 0,
            "total": 1, "comparable": 1}
    update_index(index_path, "m", info)
    assert stat.S_IMODE(os.stat(index_path).st_mode) == 0o600


def test_version_is_0_3_0():
    assert __version__ == "0.4.0"
