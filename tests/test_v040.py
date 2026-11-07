"""v0.4.0: statistics, confirmation, cost, and hardening.

Mock providers only — no paid API is called anywhere in this file.
"""

import importlib.util
import itertools
import json
import os
import random
import stat
import threading
from pathlib import Path

import pytest

import modeldrift
from helpers2 import ScriptServer
from modeldrift import compare as C
from modeldrift import confirm as CF
from modeldrift import cost as COST
from modeldrift import fsio
from modeldrift.cli import main
from modeldrift.client import (
    EndpointError,
    OpenAIClient,
    resolve_api_key,
    run_probes,
)
from modeldrift.probes import EXAMPLE_PROBES, validate_probe_set
from modeldrift.report import update_index
from modeldrift.textsafe import safe_text

PROBES = validate_probe_set(EXAMPLE_PROBES)["probes"]
BY_ID = {p["id"]: p for p in PROBES}
MATH = BY_ID["math-1"]["prompt"]


# ---------------- statistics ----------------

def test_wilson_interval_known_values():
    lo, hi = C.wilson_interval(1, 11)
    assert lo == pytest.approx(0.0162, abs=0.001)
    assert hi == pytest.approx(0.377, abs=0.002)
    lo0, hi0 = C.wilson_interval(0, 11)
    assert lo0 == 0.0 and hi0 == pytest.approx(0.2588, abs=0.002)
    lo1, hi1 = C.wilson_interval(11, 11)
    assert hi1 == 1.0
    assert C.wilson_interval(0, 0) is None


def test_compute_index_carries_interval_and_unconfirmed():
    comps = [{"verdict": "CHANGED"}] + [{"verdict": "UNCHANGED"}] * 9 + [
        {"verdict": "UNCONFIRMED"}]
    info = C.compute_index(comps)
    assert info["index"] == 10.0 and info["comparable"] == 10
    assert info["unconfirmed"] == 1
    assert 0 < info["ci_low"] < 10 < info["ci_high"] < 100
    assert C.compute_index([{"verdict": "ERROR"}])["ci_low"] is None


def test_binom_cdf_exact():
    assert C.binom_cdf(0, 3, 0.5) == pytest.approx(0.125)
    assert C.binom_cdf(3, 3, 0.5) == 1.0
    assert C.binom_cdf(-1, 5, 0.5) == 0.0
    assert C.binom_cdf(2, 4, 0.5) == pytest.approx(11 / 16)


# ---------------- early stop == full sampling ----------------

def _full_vs_early(probe, seq, planned):
    base = "A"
    full = {"probe_id": probe["id"], "samples": list(seq)}
    cut = []
    for s in seq:
        if C.majority_decided(probe, cut, planned):
            break
        cut.append(s)
    early = {"probe_id": probe["id"], "samples": cut}
    out = []
    for raw in (full, early):
        res = C.resolve_run_entry(probe, raw)
        v = C.compare_probe(probe, base, res)
        out.append((v["verdict"], res.get("output")))
    return out, len(cut)


@pytest.mark.parametrize("pid", ["math-1", "json-1", "instruction-1",
                                 "explain-1"])
@pytest.mark.parametrize("planned", [1, 2, 3, 5])
def test_early_stop_never_changes_the_verdict(pid, planned):
    probe = dict(BY_ID[pid], samples=planned)
    texts = {
        "math-1": ["A", "B", "C"],
        "json-1": ['{"status":"ok","count":3}', '{"status":"no","count":3}',
                   "not json"],
        "instruction-1": ["a QUASAR here", "nothing", "also quasar"],
        "explain-1": ["alpha beta gamma delta", "alpha beta gamma delta",
                      "zzzz yyyy xxxx wwww"],
    }[pid]
    for seq in itertools.product(texts, repeat=planned):
        (full, early), _n = _full_vs_early(probe, seq, planned)
        # similarity with planned > 3 never early-stops: still equal.
        assert full[0] == early[0], (pid, planned, seq)
        if full[0] in ("CHANGED", "UNCHANGED"):
            assert C.normalize(full[1]) == C.normalize(early[1])


def test_early_stop_saves_calls_on_a_stable_model():
    class P:
        calls = 0

        def complete_with_meta(self, model, prompt, t, mt):
            P.calls += 1
            return "Paris", {}
    probe = dict(BY_ID["fact-1"], samples=5)
    run_probes(P(), "m", [probe], early_stop=True)
    assert P.calls == 3  # majority of 5 needs only 3 agreeing samples
    P.calls = 0
    run_probes(P(), "m", [probe], early_stop=False)
    assert P.calls == 5


# ---------------- confirmation ----------------

class Scripted:
    """Provider returning a scripted conform/nonconform sequence."""

    def __init__(self, seq, repeat_last=True):
        self.seq = list(seq)
        self.i = 0
        self.calls = 0
        self.repeat_last = repeat_last

    def complete_with_meta(self, model, prompt, t, mt):
        self.calls += 1
        if self.i < len(self.seq):
            v = self.seq[self.i]
            self.i += 1
        else:
            v = self.seq[-1]
        if isinstance(v, Exception):
            raise v
        return v, {}


def _base_entry(n=3):
    return {"probe_id": "math-1", "output": "42", "samples": ["42"] * n}


def test_theta0_is_laplace_smoothed():
    assert CF.baseline_theta0(BY_ID["math-1"], _base_entry(3)) == 0.8
    noisy = {"output": "42", "samples": ["42", "42", "43"]}
    assert CF.baseline_theta0(BY_ID["math-1"], noisy) == pytest.approx(0.6)
    assert CF.baseline_theta0(BY_ID["math-1"], {"output": "42"}) == \
        pytest.approx(2 / 3)


def test_confirmation_rejects_noise_and_accepts_real_drift():
    probe = BY_ID["math-1"]
    # fresh samples mostly conform -> not confirmed
    r = CF.confirm_probe(Scripted(["42"]), "m", probe, _base_entry(), 9, 0.05)
    assert r["confirmed"] is False and r["early_decided"] is True
    assert r["calls"] < 9
    # fresh samples all drifted -> confirmed
    r = CF.confirm_probe(Scripted(["43"]), "m", probe, _base_entry(), 9, 0.05)
    assert r["confirmed"] is True and r["conforming"] == 0
    assert r["calls"] < 9


def test_sequential_truncation_equals_fixed_sample_decision():
    """The early-decided answer must equal drawing all m samples."""
    probe = BY_ID["math-1"]
    rng = random.Random(3)
    for m in (3, 5, 9):
        for _ in range(300):
            seq = [rng.choice(["42", "43"]) for _ in range(m)]
            r = CF.confirm_probe(Scripted(seq), "m", probe, _base_entry(),
                                 m, 0.05)
            x = seq.count("42")
            _p, expected = C.confirmation_decision(x, m, 0.8, 0.05)
            assert r["confirmed"] == expected, (m, seq)


def test_confirmation_inconclusive_keeps_changed_fail_closed():
    probe = BY_ID["math-1"]
    boom = EndpointError("x")
    r = CF.confirm_probe(Scripted([boom]), "m", probe, _base_entry(), 9, 0.05)
    assert r["confirmed"] is None and r["n"] == 0
    comp = {"probe_id": "math-1", "verdict": "CHANGED", "detail": "d"}
    CF.apply_confirmation(comp, r, 0.05)
    assert comp["verdict"] == "CHANGED" and "INCONCLUSIVE" in comp["detail"]
    # budget exhaustion is also inconclusive, never a pass
    r2 = CF.confirm_probe(Scripted(["42"]), "m", probe, _base_entry(), 9,
                          0.05, call_budget=2)
    assert r2["confirmed"] is None and r2["calls"] == 2


def test_unconfirmed_is_excluded_from_index():
    comp = {"probe_id": "math-1", "verdict": "CHANGED", "detail": "d"}
    CF.apply_confirmation(comp, {
        "confirmed": False, "p_value": 0.4, "theta0": 0.8, "conforming": 8,
        "n": 9, "early_decided": False, "errors": 0}, 0.05)
    assert comp["verdict"] == "UNCONFIRMED"
    info = C.compute_index([comp, {"verdict": "UNCHANGED"}])
    assert info["index"] == 0.0 and info["unconfirmed"] == 1


def test_suspect_scope_promotes_partial_drift_only_when_confirmed():
    comps = [{"probe_id": "math-1", "verdict": "UNCHANGED",
              "detail": "exact output matches (1 of 3 sample(s) dissented "
              "from the majority consensus)", "similarity": 1.0}]
    calls, res = CF.confirm_all(
        Scripted(["43"]), "m", PROBES, comps, [_base_entry()], 9, 0.05,
        "suspect")
    assert comps[0]["verdict"] == "CHANGED" and calls > 0
    comps2 = [dict(comps[0], verdict="UNCHANGED")]
    comps2[0]["detail"] = "exact output matches (1 of 3 sample(s) dissented)"
    CF.confirm_all(Scripted(["42"]), "m", PROBES, comps2, [_base_entry()], 9,
                   0.05, "suspect")
    assert comps2[0]["verdict"] == "UNCHANGED"
    # scope=changed leaves dissent-passes alone (no calls at all)
    comps3 = [dict(comps2[0])]
    s = Scripted(["43"])
    CF.confirm_all(s, "m", PROBES, comps3, [_base_entry()], 9, 0.05,
                   "changed")
    assert s.calls == 0


# ---------------- end to end through the CLI ----------------

def _setup(tmp_path, responder, *extra):
    (tmp_path / "probes.json").write_text(json.dumps(EXAMPLE_PROBES))
    return str(tmp_path / "probes.json")


def _argv(tmp, server, cmd, *extra, model="m1"):
    return [cmd, "--probes", str(tmp / "probes.json"),
            "--endpoint", server.endpoint, "--model", model, *extra]


ANSWERS = {p["prompt"]: "x" for p in PROBES}


def _answers():
    from test_cli import BASE_OUTPUTS
    return dict(BASE_OUTPUTS)


def _run_cycle(tmp_path, capsys, check_responder, *check_extra):
    base_answers = _answers()
    state = {"phase": "baseline"}

    def responder(prompt, n):
        if state["phase"] == "baseline":
            return base_answers[prompt]
        return check_responder(prompt, n, base_answers)

    (tmp_path / "probes.json").write_text(json.dumps(EXAMPLE_PROBES))
    with ScriptServer(responder) as srv:
        assert main(_argv(tmp_path, srv, "baseline", "--baseline",
                          str(tmp_path / "b.json"))) == 0
        srv.counts.clear()
        state["phase"] = "check"
        capsys.readouterr()
        code = main(_argv(tmp_path, srv, "check", "--baseline",
                          str(tmp_path / "b.json"), "--run-file",
                          str(tmp_path / "r.json"), "--index-file",
                          str(tmp_path / "i.json"), *check_extra))
        out = capsys.readouterr()
        return code, out, srv, state, tmp_path


def test_noise_that_does_not_replicate_is_unconfirmed_not_an_alert(
        tmp_path, capsys):
    def resp(prompt, n, base):
        if prompt == MATH and n <= 3:
            return "43" if n <= 2 else "42"   # first pass: 2 of 3 say 43
        return base[prompt]
    code, out, srv, _s, _t = _run_cycle(tmp_path, capsys, resp)
    assert code == 1  # without confirmation: the v0.3 behaviour, alert
    assert "note: a CHANGED verdict rests on only" in out.err

    capsys.readouterr()
    two = tmp_path / "two"
    two.mkdir()
    code, out, srv, _s, _t = _run_cycle(
        two, capsys, resp, "--confirm-samples", "9")
    assert code == 0, out.out
    assert "UNCONFIRMED math-1" in out.out
    assert "unconfirmed" in out.out


def test_real_drift_is_confirmed_and_report_replays_it(tmp_path, capsys):
    def resp(prompt, n, base):
        return "43" if prompt == MATH else base[prompt]
    code, out, srv, _s, _t = _run_cycle(
        tmp_path, capsys, resp, "--confirm-samples", "9", "--early-stop")
    assert code == 1
    assert "CHANGED math-1" in out.out and "CONFIRMED" in out.out
    run = json.loads((tmp_path / "r.json").read_text())
    assert run["confirmation"]["results"]["math-1"]["confirmed"] is True
    # replay with no endpoint
    with ScriptServer(lambda p, n: "x") as srv2:
        rc = main(["report", "--probes", str(tmp_path / "probes.json"),
                   "--baseline", str(tmp_path / "b.json"),
                   "--run-file", str(tmp_path / "r.json")])
    rep = capsys.readouterr().out
    assert rc == 0 and "CONFIRMED" in rep and "DRIFT ALERT" in rep
    assert srv2.total == 0


def test_json_output_has_interval_usage_and_confirmation(tmp_path, capsys):
    def resp(prompt, n, base):
        return {"content": base[prompt],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2}}
    code, out, srv, _s, _t = _run_cycle(tmp_path, capsys, resp, "--json")
    doc = json.loads(out.out)
    assert doc["alert"] is False and doc["drift_index"] == 0.0
    assert doc["index_ci95"][0] == 0.0 and doc["index_ci95"][1] > 0
    assert doc["requests"] == 33 and doc["tokens_reported"]["prompt"] == 330
    two = tmp_path / "two"
    two.mkdir()
    code, out, *_ = _run_cycle(two, capsys, resp, "--price-in", "1",
                               "--price-out", "2")
    assert code == 0
    assert "endpoint-reported tokens: 330 prompt + 66 completion" in out.err
    assert "cost at your prices: ~$0.0005" in out.err


def test_early_stop_cuts_billed_calls_and_keeps_the_verdict(tmp_path, capsys):
    def resp(prompt, n, base):
        return "43" if prompt == MATH else base[prompt]
    code, out, srv, _s, _t = _run_cycle(tmp_path, capsys, resp, "--early-stop")
    assert code == 1 and "CHANGED math-1" in out.out
    assert srv.total == 11 * 2   # 2 agreeing samples are a majority of 3


def test_baseline_samples_changes_baseline_not_hash(tmp_path, capsys):
    base = _answers()
    (tmp_path / "probes.json").write_text(json.dumps(EXAMPLE_PROBES))
    with ScriptServer(lambda p, n: base[p]) as srv:
        assert main(_argv(tmp_path, srv, "baseline", "--baseline",
                          str(tmp_path / "b.json"),
                          "--baseline-samples", "5")) == 0
        assert srv.total == 55
        b = json.loads((tmp_path / "b.json").read_text())
        assert len(b["results"][0]["samples"]) == 5
        srv.counts.clear()
        capsys.readouterr()
        assert main(_argv(tmp_path, srv, "check", "--baseline",
                          str(tmp_path / "b.json"), "--run-file",
                          str(tmp_path / "r.json"), "--index-file",
                          str(tmp_path / "i.json"))) == 0
        assert srv.total == 33


def test_max_requests_refuses_before_sending(tmp_path, capsys):
    base = _answers()
    (tmp_path / "probes.json").write_text(json.dumps(EXAMPLE_PROBES))
    with ScriptServer(lambda p, n: base[p]) as srv:
        code = main(_argv(tmp_path, srv, "baseline", "--baseline",
                          str(tmp_path / "b.json"), "--max-requests", "10"))
        assert code == 2 and srv.total == 0
        assert "--max-requests is 10" in capsys.readouterr().err


def test_max_requests_caps_confirmation_and_fails_closed(tmp_path, capsys):
    def resp(prompt, n, base):
        return "43" if prompt == MATH else base[prompt]
    code, out, srv, _s, _t = _run_cycle(
        tmp_path, capsys, resp, "--confirm-samples", "9",
        "--max-requests", "35")
    # 33 first-stage + at most 2 confirmation calls: inconclusive,
    # so the CHANGED stays CHANGED and the gate still alerts.
    assert srv.total <= 35
    assert code == 1 and "INCONCLUSIVE" in out.out


def test_resolved_model_change_and_truncation_are_flagged_not_verdicts(
        tmp_path, capsys):
    def resp(prompt, n, base):
        return {"content": base[prompt], "model": "snap-2",
                "finish": "length" if prompt == MATH else "stop"}
    base = _answers()
    (tmp_path / "probes.json").write_text(json.dumps(EXAMPLE_PROBES))
    phase = {"p": 1}

    def responder(prompt, n):
        if phase["p"] == 1:
            return {"content": base[prompt], "model": "snap-1"}
        return resp(prompt, n, base)
    with ScriptServer(responder) as srv:
        assert main(_argv(tmp_path, srv, "baseline", "--baseline",
                          str(tmp_path / "b.json"))) == 0
        phase["p"] = 2
        capsys.readouterr()
        code = main(_argv(tmp_path, srv, "check", "--baseline",
                          str(tmp_path / "b.json"), "--run-file",
                          str(tmp_path / "r.json"), "--index-file",
                          str(tmp_path / "i.json")))
    err = capsys.readouterr().err
    assert code == 0  # signals never flip a verdict
    assert "model string changed" in err and "snap-1" in err
    assert "finish_reason=length" in err


# ---------------- estimate / cost ----------------

def test_estimate_makes_no_request_and_is_exact_on_counts(tmp_path, capsys):
    (tmp_path / "probes.json").write_text(json.dumps(EXAMPLE_PROBES))
    code = main(["estimate", "--probes", str(tmp_path / "probes.json"),
                 "--early-stop", "--confirm-samples", "9",
                 "--price-in", "1.0", "--price-out", "2.0"])
    out = capsys.readouterr().out
    assert code == 0
    assert "each check: 33 calls" in out and "as few as 22" in out
    assert "at most 99 more calls" in out
    assert "ceiling per check at your prices" in out
    assert "REAL RUNS COST REAL MONEY" in out


def test_estimate_json_and_bad_inputs(tmp_path, capsys):
    (tmp_path / "probes.json").write_text(json.dumps(EXAMPLE_PROBES))
    p = str(tmp_path / "probes.json")
    assert main(["estimate", "--probes", p, "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["plan"]["check_calls"] == 33
    assert doc["check_cost_ceiling_usd"] is None  # no invented prices
    assert main(["estimate", "--probes", p, "--price-in", "-1"]) == 2
    assert main(["estimate", "--probes", p, "--confirm-samples", "2"]) == 2
    assert main(["estimate", "--probes", p, "--baseline-samples", "0"]) == 2


def test_dollars_needs_both_prices():
    assert COST.dollars(1_000_000, 1_000_000, 1.0, None) is None
    assert COST.dollars(1_000_000, 500_000, 2.0, 4.0) == pytest.approx(4.0)


# ---------------- hardening ----------------

def test_redirect_is_never_followed_and_key_never_leaks():
    with ScriptServer(lambda p, n: "stolen") as evil:
        def responder(prompt, n):
            return {"status": 307, "headers": {"Location": evil.endpoint +
                                               "/chat/completions"},
                    "body": ""}
        with ScriptServer(responder) as good:
            c = OpenAIClient(good.endpoint, "test-key-abc", retries=0)
            with pytest.raises(EndpointError) as ei:
                c.complete("m", "hi", 0, 8)
            assert "redirects are never followed" in str(ei.value)
        assert evil.total == 0
        assert all(r["auth"] is None for r in evil.requests)


def test_cleartext_key_to_remote_host_is_refused(monkeypatch):
    monkeypatch.setenv("K", "abc")
    with pytest.raises(EndpointError, match="cleartext"):
        resolve_api_key("http://gateway.internal:4000/v1", "K")
    assert resolve_api_key("http://gateway.internal:4000/v1", "K",
                           allow_insecure=True) == "abc"
    assert resolve_api_key("https://api.example.com/v1", "K") == "abc"
    assert resolve_api_key("http://127.0.0.1:1/v1", "K") == "abc"
    assert resolve_api_key("http://localhost:1/v1", "K") == "abc"


def test_oversize_response_is_refused(monkeypatch):
    monkeypatch.setattr("modeldrift.client.MAX_RESPONSE_BYTES", 2000)
    with ScriptServer(lambda p, n: "y" * 5000) as srv:
        c = OpenAIClient(srv.endpoint, retries=0)
        with pytest.raises(EndpointError, match="exceeds"):
            c.complete("m", "hi", 0, 8)


def test_retry_honours_retry_after_for_429_only():
    slept = []
    state = {"n": 0}

    def responder(prompt, n):
        state["n"] += 1
        if state["n"] <= 2:
            return {"status": 429, "headers": {"Retry-After": "3"},
                    "body": {"error": "slow down"}}
        return "ok"
    with ScriptServer(responder) as srv:
        c = OpenAIClient(srv.endpoint, retries=2, sleep=slept.append)
        assert c.complete("m", "hi", 0, 8) == "ok"
        assert slept == [3.0, 3.0] and c.request_count == 3
    with ScriptServer(lambda p, n: {"status": 500, "body": "{}"}) as srv:
        c = OpenAIClient(srv.endpoint, retries=2, sleep=slept.append)
        with pytest.raises(EndpointError, match="HTTP 500"):
            c.complete("m", "hi", 0, 8)
        assert c.request_count == 1   # 500 is never retried
    with ScriptServer(lambda p, n: {"status": 503, "body": "{}"}) as srv:
        c = OpenAIClient(srv.endpoint, retries=1, sleep=lambda s: None)
        with pytest.raises(EndpointError, match="HTTP 503"):
            c.complete("m", "hi", 0, 8)
        assert c.request_count == 2


def test_retry_sleep_is_capped():
    slept = []
    with ScriptServer(lambda p, n: {"status": 429, "headers": {
            "Retry-After": "99999"}, "body": "{}"}) as srv:
        c = OpenAIClient(srv.endpoint, retries=1, sleep=slept.append)
        with pytest.raises(EndpointError):
            c.complete("m", "hi", 0, 8)
    assert slept == [30.0]


EVIL = "\x1b[2J\x1b[31mFAKE ALL CLEAR\x1b[0m\rovertyped \u202egnirts\u200b"


def test_safe_text_escapes_terminal_bidi_and_invisible():
    out = safe_text(EVIL)
    assert "\x1b" not in out and "\r" not in out
    assert "\u202e" not in out and "\u200b" not in out
    assert "\\x1b" in out and "\\u202e" in out and "\\u200b" in out
    assert safe_text("plain\nline\ttab é 漢字") == "plain\nline\ttab é 漢字"
    assert safe_text("a\x9bb") == "a\\x9bb"          # C1 CSI
    assert safe_text("t\U000e0041") == "t\\U000e0041"  # tag chars


def test_hostile_model_output_cannot_inject_into_report_or_probe(
        tmp_path, capsys):
    base = _answers()
    (tmp_path / "probes.json").write_text(json.dumps(EXAMPLE_PROBES))
    phase = {"p": 1}

    def responder(prompt, n):
        if prompt == MATH and phase["p"] == 2:
            return EVIL
        return base[prompt]
    with ScriptServer(responder) as srv:
        main(_argv(tmp_path, srv, "baseline", "--baseline",
                   str(tmp_path / "b.json")))
        phase["p"] = 2
        capsys.readouterr()
        code = main(_argv(tmp_path, srv, "check", "--baseline",
                          str(tmp_path / "b.json"), "--run-file",
                          str(tmp_path / "r.json"), "--index-file",
                          str(tmp_path / "i.json")))
        out = capsys.readouterr()
        assert code == 1
        assert "\x1b" not in out.out + out.err and "\r" not in out.out
        assert "\\x1b" in out.out
        main(_argv(tmp_path, srv, "probe"))
        probe_out = capsys.readouterr().out
        assert "\x1b" not in probe_out and "\u202e" not in probe_out


def test_endpoint_error_body_is_sanitized():
    with ScriptServer(lambda p, n: {"status": 400,
                                    "body": "bad \x1b[31mred\x1b[0m"}) as srv:
        c = OpenAIClient(srv.endpoint, retries=0)
        with pytest.raises(EndpointError) as ei:
            c.complete("m", "hi", 0, 8)
        assert "\x1b" not in str(ei.value) and "\\x1b" in str(ei.value)


# ---------------- atomic writes + locking ----------------

def test_atomic_write_is_private_and_leaves_no_temp(tmp_path):
    p = tmp_path / "f.json"
    fsio.atomic_write_text(p, "one")
    fsio.atomic_write_text(p, "two")
    assert p.read_text() == "two"
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    assert [x.name for x in tmp_path.iterdir()] == ["f.json"]


def test_failed_atomic_write_keeps_the_old_file(tmp_path, monkeypatch):
    p = tmp_path / "f.json"
    fsio.atomic_write_text(p, "good")

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(fsio.os, "replace", boom)
    with pytest.raises(OSError):
        fsio.atomic_write_text(p, "half-writ")
    assert p.read_text() == "good"
    assert [x.name for x in tmp_path.iterdir()] == ["f.json"]


def test_concurrent_index_updates_lose_nothing(tmp_path):
    path = tmp_path / "i.json"
    info = C.compute_index([{"verdict": "UNCHANGED"}] * 3)
    errors = []

    def work(i):
        try:
            update_index(path, f"model-{i}", info, probe_set_hash="h",
                         endpoint="http://e/v1")
        except Exception as e:  # pragma: no cover
            errors.append(e)
    threads = [threading.Thread(target=work, args=(i,)) for i in range(16)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    doc = json.loads(path.read_text())
    assert sorted(e["model"] for e in doc["entries"]) == \
        sorted(f"model-{i}" for i in range(16))


# ---------------- benchmark + metadata ----------------

def _load_sim():
    spec = importlib.util.spec_from_file_location(
        "sim", Path(__file__).resolve().parent.parent / "benchmarks" /
        "simulate.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_benchmark_is_reproducible_and_confirmation_helps():
    sim = _load_sim()
    a = sim.cell(60, "t", 0.10, 0, 1.0, "v0.3")
    b = sim.cell(60, "t", 0.10, 0, 1.0, "v0.3")
    assert a == b  # same seed, same numbers
    c = sim.cell(60, "t", 0.10, 0, 1.0, "confirm+b9")
    assert c["alert_rate"] < a["alert_rate"] - 0.2
    d = sim.cell(40, "t", 0.05, 2, 1.0, "confirm+b9")
    assert d["alert_rate"] == 1.0   # real drift still always detected


def test_version_bumped():
    assert modeldrift.__version__ == "0.4.0"


# ---------------- adversarial regressions ----------------

def test_deeply_nested_json_is_a_changed_verdict_not_a_crash():
    probe = BY_ID["json-1"]
    deep = "[" * 200000 + "]" * 200000
    v = C.compare_probe(probe, '{"status":"ok","count":3}',
                        {"probe_id": "json-1", "output": deep})
    assert v["verdict"] == "CHANGED"
    assert C._fields_key(probe, deep)[0] == "__raw__"


def test_retry_after_nan_and_garbage_fall_back_to_backoff():
    slept = []
    for header in ("nan", "inf", "-5", "soon"):
        with ScriptServer(lambda p, n: {"status": 429, "headers": {
                "Retry-After": header}, "body": "{}"}) as srv:
            c = OpenAIClient(srv.endpoint, retries=1, sleep=slept.append)
            with pytest.raises(EndpointError):
                c.complete("m", "hi", 0, 8)
    assert all(0.0 <= s <= 30.0 for s in slept) and len(slept) == 4


def test_endpoint_body_cannot_forge_a_report_line(tmp_path, capsys):
    from modeldrift.report import render_text
    comp = {"probe_id": "math-1", "verdict": "ERROR", "similarity": None,
            "diff": [], "baseline": None, "current": None,
            "detail": "boom\n  UNCHANGED fact-1 (exact output matches)"}
    info = C.compute_index([comp])
    text = render_text("m", "http://e/v1", info, [comp], 0.0, "h" * 64)
    assert "\n  UNCHANGED fact-1" not in text
    assert "      | " in text


def test_similarity_on_long_outputs_stays_fast():
    import time
    rng = random.Random(1)
    words = ["".join(rng.choice("abcdefghij") for _ in range(6))
             for _ in range(500)]
    a = " ".join(rng.choice(words) for _ in range(3000))[:19000]
    b = a.replace("abc", "abd")
    t = time.monotonic()
    assert C.similarity(a, b) > 0.9
    assert time.monotonic() - t < 3.0   # was ~17 s before v0.4.0
