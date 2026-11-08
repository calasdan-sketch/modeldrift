"""Round 5: author pin, golden files, property tests, upgrade path,
terminal hardening, Prometheus format. Mock providers only; no paid
API is called anywhere in this file."""

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

import modeldrift
from golden_input import args as golden_args
from helpers import FakeOpenAIServer
from modeldrift import compare as C
from modeldrift import formats as F
from modeldrift import fsio
from modeldrift import history as H
from modeldrift import report as R
from modeldrift.cli import main
from modeldrift.probes import EXAMPLE_PROBES, validate_probe_set
from modeldrift.textsafe import safe_text

ROOT = Path(__file__).resolve().parent.parent
GOLDEN = Path(__file__).resolve().parent / "golden"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "v030"
AUTHOR = "Calas Automations Inc."

# ---------------- author line ----------------

def test_author_is_exactly_the_company_everywhere():
    assert modeldrift.__author__ == AUTHOR
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert f'authors = [{{ name = "{AUTHOR}" }}]' in pyproject
    assert f'maintainers = [{{ name = "{AUTHOR}" }}]' in pyproject
    # name only: no invented email
    assert "email" not in pyproject
    assert (f"Copyright (c) 2026 {AUTHOR}\n"
            in (ROOT / "LICENSE").read_text(encoding="utf-8"))
    # private repo: no GitHub URL in package metadata
    assert "github.com" not in pyproject


def test_version_output_names_the_author(capsys):
    with pytest.raises(SystemExit) as e:
        main(["--version"])
    assert e.value.code == 0
    out = capsys.readouterr().out
    assert out.startswith(f"modeldrift {modeldrift.__version__} ")
    assert AUTHOR in out


def test_reports_carry_tool_metadata():
    doc = R.render_json(*golden_args(), True)
    assert doc["tool"] == {"name": "modeldrift",
                           "version": modeldrift.__version__,
                           "author": AUTHOR}
    junit = F.render_junit(*golden_args())
    assert f"modeldrift {modeldrift.__version__} ({AUTHOR})" in junit


def test_version_is_consistent_in_pyproject_and_changelog():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert f'version = "{modeldrift.__version__}"' in pyproject
    assert f"## {modeldrift.__version__}" in (
        ROOT / "CHANGELOG.md").read_text(encoding="utf-8")


# ---------------- golden files ----------------

def _golden(name, actual):
    path = GOLDEN / name
    if os.environ.get("MODELDRIFT_UPDATE_GOLDEN") == "1":
        path.write_text(actual, encoding="utf-8", newline="\n")
    assert actual == path.read_text(encoding="utf-8"), (
        f"{name} changed; if intended, regenerate with "
        "MODELDRIFT_UPDATE_GOLDEN=1 and review the diff")


def test_golden_text():
    _golden("text.txt", R.render_text(*golden_args()))


def test_golden_json():
    _golden("json.json", json.dumps(
        R.render_json(*golden_args(), True), indent=2, sort_keys=True) + "\n")


def test_golden_markdown():
    _golden("markdown.md", F.render_markdown(*golden_args()))


def test_golden_junit():
    _golden("junit.xml", F.render_junit(*golden_args()))


def test_golden_prometheus():
    _golden("prometheus.prom", F.render_prometheus(*golden_args()))


# ---------------- Prometheus: reference parser ----------------

_SAMPLE = re.compile(
    r'^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*)\})? (-?[0-9.]+(?:e[+-]?[0-9]+)?)$')


def _parse_labels(body):
    """Independent reference parser for the 0.4.0 label syntax."""
    labels, i = {}, 0
    while i < len(body):
        eq = body.index("=", i)
        name = body[i:eq]
        assert re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", name), name
        assert body[eq + 1] == '"'
        j, val = eq + 2, []
        while body[j] != '"':
            if body[j] == "\\":
                val.append({"\\": "\\", '"': '"', "n": "\n"}[body[j + 1]])
                j += 2
            else:
                val.append(body[j])
                j += 1
        labels[name] = "".join(val)
        i = j + 1
        if i < len(body):
            assert body[i] == ","
            i += 1
    return labels


def _parse_prom(text):
    assert text.endswith("\n") and "\r" not in text
    samples = []
    for line in text.splitlines():
        if line.startswith("#"):
            assert re.match(r"# (HELP|TYPE) [a-zA-Z_:][a-zA-Z0-9_:]* ", line)
            continue
        m = _SAMPLE.match(line)
        assert m, f"not a valid sample line: {line!r}"
        samples.append((m.group(1), _parse_labels(m.group(2) or ""),
                        float(m.group(3))))
    return samples


def test_prometheus_golden_parses_and_values_are_right():
    samples = _parse_prom(F.render_prometheus(*golden_args()))
    by = {}
    for name, labels, val in samples:
        by.setdefault(name, []).append((labels, val))
    assert by["modeldrift_alert"][0][1] == 1.0
    assert by["modeldrift_drift_index"][0][1] == 50.0
    # round trip: the hostile model name survives label escaping
    assert by["modeldrift_alert"][0][0]["model"] == 'gpt-x "quoted" \\ back'
    counts = {lab["verdict"]: v for lab, v in by["modeldrift_probes"]}
    assert counts == {"UNCHANGED": 1, "CHANGED": 1, "UNSTABLE": 1,
                      "UNCONFIRMED": 1, "ERROR": 1}
    assert "endpoint" not in by["modeldrift_alert"][0][0]


def test_check_and_report_accept_format_prometheus(tmp_path, capsys):
    with FakeOpenAIServer() as srv:
        probes = validate_probe_set(EXAMPLE_PROBES)["probes"]
        for p in probes:
            srv.outputs[p["prompt"]] = _truth(p)
        pf = tmp_path / "p.json"
        pf.write_text(json.dumps(EXAMPLE_PROBES))
        common = ["--probes", str(pf), "--model", "m",
                  "--endpoint", srv.endpoint]
        assert main(["baseline", *common, "--baseline",
                     str(tmp_path / "b.json"), "--no-history"]) == 0
        capsys.readouterr()
        assert main(["check", *common, "--baseline", str(tmp_path / "b.json"),
                     "--run-file", str(tmp_path / "r.json"),
                     "--index-file", str(tmp_path / "i.json"),
                     "--no-history", "--format", "prometheus"]) == 0
        out = capsys.readouterr().out
        assert ('modeldrift_alert{model="m",probe_set="'
                in out)
        assert main(["report", "--probes", str(pf),
                     "--baseline", str(tmp_path / "b.json"),
                     "--run-file", str(tmp_path / "r.json"),
                     "--format", "prometheus"]) == 0
        assert "modeldrift_drift_index{" in capsys.readouterr().out


def _truth(probe):
    spec = importlib.util.spec_from_file_location(
        "sim5", ROOT / "benchmarks" / "simulate.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.variant(probe, "truth")


# ---------------- JUnit XML always well-formed ----------------


def test_junit_failure_body_keeps_one_line_per_diff_line():
    root = ET.fromstring(F.render_junit(*golden_args()).encode("utf-8"))
    failure = root.find("testcase/failure")
    assert failure.text.splitlines() == ["- 42", "+ forty-two <b>&</b>"]


# ---------------- hostile text: terminal safety ----------------

@pytest.mark.parametrize("cp", [0xAD, 0x206A, 0x206F, 0x2065, 0xFFF9, 0xFFFB,
                                0x1D173, 0x034F, 0xD800, 0xE000, 0x3164,
                                0x180B, 0x2028, 0x202E, 0x200D, 0x0085,
                                0xE0041])
def test_invisible_and_layout_characters_are_escaped(cp):
    out = safe_text("a" + chr(cp) + "b")
    assert chr(cp) not in out and out.startswith("a\\") and out.endswith("b")


def test_ordinary_non_ascii_text_is_left_alone():
    assert safe_text("café 中文 😀 ñ\tx\ny") == "café 中文 😀 ñ\tx\ny"


@pytest.mark.parametrize("env", [{"PYTHONIOENCODING": "ascii"},
                                 {"PYTHONIOENCODING": "cp1252"},
                                 {"PYTHONIOENCODING": "utf-8"}])
def test_unprintable_model_output_never_gives_a_traceback(tmp_path, env):
    """Lone surrogate + CJK in an answer on an ASCII / cp1252 console."""
    with FakeOpenAIServer() as srv:
        probes = validate_probe_set(EXAMPLE_PROBES)["probes"]
        for p in probes:
            srv.outputs[p["prompt"]] = _truth(p)
        pf = tmp_path / "p.json"
        pf.write_text(json.dumps(EXAMPLE_PROBES))
        base = ["--probes", str(pf), "--model", "m", "--endpoint", srv.endpoint]
        e = dict(os.environ, PYTHONPATH=str(ROOT), **env)

        def run(*a):
            return subprocess.run([sys.executable, "-m", "modeldrift", *a],
                                  cwd=tmp_path, env=e, capture_output=True)
        assert run("baseline", *base, "--no-history").returncode == 0
        srv.outputs[probes[0]["prompt"]] = "\ud800 中文 ‮ evil"
        r = run("check", *base, "--no-history")
        assert r.returncode == 1  # drift alert, not a crash
        assert b"Traceback" not in r.stderr
        assert b"math-1" in r.stdout


# ---------------- statistics: differential + properties ----------------

# ---------------- upgrade path: files written by v0.3.0 ----------------

def _use_v030_files(endpoint):
    for f in FIXTURES.iterdir():
        shutil.copy(f, Path.cwd() / f.name)
    if endpoint is not None:
        b = json.loads(Path("modeldrift-baseline.json").read_text())
        b["endpoint"] = endpoint
        Path("modeldrift-baseline.json").write_text(json.dumps(b))


def test_v030_files_still_work(capsys):
    """Fixtures were produced by the real v0.3.0 code (git a55a3d6)."""
    probes = validate_probe_set(
        json.loads((FIXTURES / "modeldrift-probes.json").read_text()))["probes"]
    with FakeOpenAIServer() as srv:
        for p in probes:
            srv.outputs[p["prompt"]] = _truth(p)
        _use_v030_files(None)
        # display-only commands on old files
        assert main(["report", "--format", "markdown"]) in (0, 1)
        assert "DRIFT ALERT" in capsys.readouterr().out
        assert main(["index"]) == 0
        assert "week of" in capsys.readouterr().out
        _use_v030_files(srv.endpoint)
        # a fresh check with the new code against the old baseline
        assert main(["check", "--model", "m", "--endpoint", srv.endpoint,
                     "--early-stop", "--confirm-samples", "5"]) == 0
        out = capsys.readouterr().out
        assert "no drift alert" in out
        # the old index file gained the new fields without losing entries
        doc = json.loads(Path("modeldrift-index.json").read_text())
        assert doc["format_version"] == 1 and doc["entries"]
        assert main(["status"]) in (0, 1)
        assert main(["history", "--verify"]) == 0


# ---------------- estimate: resolution note ----------------

def test_estimate_prints_resolution(capsys):
    assert main(["init"]) == 0
    capsys.readouterr()
    assert main(["estimate", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    r = doc["resolution"]
    assert r["probes"] == 11 and r["step"] == 9.09
    assert r["ci95_if_0_changed"] == [0.0, 25.9]
    assert r["ci95_if_1_changed"] == [1.6, 37.7]
    assert main(["estimate"]) == 0
    assert "resolution: 11 probe(s)" in capsys.readouterr().out


# ---------------- Windows-only retry (logic only; not run on Windows) ----------------

def test_atomic_write_retries_replace_when_attempts_allow(tmp_path, monkeypatch):
    real, calls = os.replace, {"n": 0}

    def flaky(a, b):
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError("held open by another program")
        return real(a, b)
    monkeypatch.setattr(fsio, "_attempts", lambda: 5)
    monkeypatch.setattr(fsio.os, "replace", flaky)
    monkeypatch.setattr(fsio.time, "sleep", lambda s: None)
    fsio.atomic_write_text(tmp_path / "f.json", "{}\n")
    assert (tmp_path / "f.json").read_text() == "{}\n" and calls["n"] == 3
    assert not list(tmp_path.glob(".*.tmp"))  # no temp file left behind


def test_atomic_write_fails_at_once_off_windows(tmp_path, monkeypatch):
    def deny(a, b):
        raise PermissionError("real permission problem")
    monkeypatch.setattr(fsio.os, "replace", deny)
    if os.name != "nt":
        with pytest.raises(PermissionError):
            fsio.atomic_write_text(tmp_path / "f.json", "{}\n")
        assert not list(tmp_path.glob(".*.tmp"))


# ---------------- hostile / odd files ----------------

def test_bom_saved_probe_file_is_accepted(tmp_path, capsys):
    p = tmp_path / "bom.json"
    p.write_bytes(b"\xef\xbb\xbf" + json.dumps(EXAMPLE_PROBES).encode())
    assert main(["probe", "--probes", str(p), "--model", "m",
                 "--endpoint", "http://127.0.0.1:1/v1"]) in (0, 2)
    assert "BOM" not in capsys.readouterr().err


@pytest.mark.parametrize("payload,needle", [
    pytest.param(b"\xff\xfe\x00", "cannot read", id="bad-utf8"),
    pytest.param(b"[" * 200000, "too deeply", id="deep-nesting"),
    pytest.param(b"", "cannot read", id="empty"),
])
@pytest.mark.parametrize("flag", ["--probes", "--baseline"])
def test_unreadable_files_give_plain_errors_not_tracebacks(
        tmp_path, capsys, payload, needle, flag):
    p = tmp_path / "bad.json"
    p.write_bytes(payload)
    good = tmp_path / "good.json"
    good.write_text(json.dumps(EXAMPLE_PROBES))
    cmd = (["probe", "--model", "m"] if flag == "--probes"
           else ["report", "--probes", str(good)])
    code = main([*cmd, flag, str(p)])
    err = capsys.readouterr().err
    assert code == 2 and needle in err and "Traceback" not in err


def test_corrupt_index_with_deep_nesting_is_a_plain_error(tmp_path, capsys):
    p = tmp_path / "i.json"
    p.write_bytes(b"[" * 200000)
    code = main(["index", "--index-file", str(p)])
    assert code == 2 and "Traceback" not in capsys.readouterr().err


def test_wilson_interval_contains_its_own_estimate_at_the_edges():
    for n in (1, 7, 33, 100):
        assert C.wilson_interval(n, n)[1] == 1.0
        assert C.wilson_interval(0, n)[0] == 0.0


def test_confirmation_rejects_when_p_equals_alpha_exactly():
    """Boundary: 'reject at level alpha' means p <= alpha. Found by
    the mutation check (benchmarks/mutation_check.py): flipping <= to <
    used to pass every test."""
    p, confirmed = C.confirmation_decision(0, 1, 0.5, 0.5)
    assert p == 0.5 and confirmed is True
    p, confirmed = C.confirmation_decision(1, 1, 0.5, 0.5)
    assert p == 1.0 and confirmed is False
    assert C.confirmation_decision(0, 2, 0.5, 0.2)[1] is False  # p=.25
    assert C.confirmation_decision(0, 2, 0.5, 0.25)[1] is True


def test_history_rejects_a_forged_record_with_a_valid_hash_but_wrong_seq(
        tmp_path):
    """Found by the mutation check: only an attacker who RECOMPUTES the
    hash can edit a record, and the sequence number must still catch a
    re-numbered line."""
    p = tmp_path / "h.jsonl"
    for i in range(3):
        H.append(p, {"at": "t", "model": "m", "outcome": "ok", "index": i})
    lines = p.read_text().splitlines()
    rec = json.loads(lines[1])
    rec["seq"] = 7
    rec["hash"] = H.line_hash(rec)
    lines[1] = H._canon(rec)
    p.write_text("\n".join(lines) + "\n")
    v = H.verify(p)
    assert not v["ok"] and any("sequence number" in x for x in v["problems"])


def test_wilson_interval_never_excludes_its_estimate_exhaustive():
    """Every (k, n) up to n = 399. Without the clamp, k == n fails for
    n = 4, 10, 14, 19, ... by one float ulp."""
    for n in range(1, 400):
        for k in range(n + 1):
            lo, hi = C.wilson_interval(k, n)
            assert 0.0 <= lo <= k / n <= hi <= 1.0, (k, n)
