"""Round 3: deadline, audit history, CI formats, index history.

Mock providers only — no paid API is called anywhere in this file.
"""

import json
import socket
import threading
import time
import xml.etree.ElementTree as ET

import pytest

from helpers2 import ScriptServer
from modeldrift import fsio
from modeldrift import formats as F
from modeldrift import history as H
from modeldrift import report as R
from modeldrift.cli import main
from modeldrift.client import EndpointError, OpenAIClient
from modeldrift.probes import EXAMPLE_PROBES

from test_cli import BASE_OUTPUTS

INFO = {"index": 50.0, "changed": 5, "unchanged": 5, "errors": 0,
        "total": 10, "comparable": 10, "unstable": 0, "unconfirmed": 0,
        "ci_low": 20.0, "ci_high": 80.0}
CLEAN = dict(INFO, index=0.0, changed=0, unchanged=10)


# ---------------- slow-drip / deadline ----------------

def _drip_server(port_holder, stop):
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", 0))
    s.listen(5)
    s.settimeout(0.2)
    port_holder.append(s.getsockname()[1])

    def run():
        while not stop.is_set():
            try:
                c, _ = s.accept()
            except OSError:
                continue
            c.recv(65536)
            try:
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")
                while not stop.is_set():
                    c.sendall(b" ")
                    time.sleep(0.2)
            except OSError:
                pass
            finally:
                c.close()
        s.close()
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def test_drip_feeding_endpoint_cannot_outlive_the_timeout():
    stop, port = threading.Event(), []
    _drip_server(port, stop)
    while not port:
        time.sleep(0.01)
    try:
        c = OpenAIClient(f"http://127.0.0.1:{port[0]}/v1", timeout=1,
                         retries=0)
        t0 = time.monotonic()
        with pytest.raises(EndpointError, match="not completed within"):
            c.complete("m", "hi", 0, 8)
        assert time.monotonic() - t0 < 5
    finally:
        stop.set()


def test_run_deadline_stops_sending_and_fails_closed(tmp_path, capsys):
    (tmp_path / "p.json").write_text(json.dumps(EXAMPLE_PROBES))

    def slow(prompt, n):
        time.sleep(0.15)
        return BASE_OUTPUTS[prompt]

    with ScriptServer(slow) as srv:
        code = main(["baseline", "--probes", str(tmp_path / "p.json"),
                     "--endpoint", srv.endpoint, "--model", "m",
                     "--baseline", str(tmp_path / "b.json"),
                     "--deadline", "0.5", "--retries", "0"])
        sent = sum(srv.counts.values())
    assert code == 2                      # partial baseline refused
    assert not (tmp_path / "b.json").exists()
    assert sent < 33
    assert "deadline" in capsys.readouterr().err


def test_bad_deadline_and_timeout_are_refused(tmp_path, capsys):
    (tmp_path / "p.json").write_text(json.dumps(EXAMPLE_PROBES))
    for flag, val in (("--deadline", "0"), ("--deadline", "-3"),
                      ("--deadline", "nan"), ("--timeout", "0")):
        assert main(["probe", "--probes", str(tmp_path / "p.json"),
                     "--endpoint", "http://127.0.0.1:9/v1", "--model", "m",
                     flag, val]) == 2
        err = capsys.readouterr().err
        assert flag in err, err           # refused for the right reason


# ---------------- index keeps the worst result of the week ----------------

def test_clean_recheck_does_not_erase_an_earlier_alert(tmp_path):
    from datetime import date
    p = tmp_path / "i.json"
    R.update_index(p, "m", INFO, day=date(2026, 11, 2),
                   probe_set_hash="h", endpoint="e")
    R.update_index(p, "m", CLEAN, day=date(2026, 11, 3),
                   probe_set_hash="h", endpoint="e")
    (e,) = R.read_index(p)["entries"]
    assert e["index"] == 0.0 and e["max_index"] == 50.0 and e["checks"] == 2
    assert "worst of 2 checks this week 50.00" in R.render_index_text(
        R.read_index(p))


def test_old_entries_without_new_fields_still_render(tmp_path):
    doc = {"format_version": 1, "entries": [{
        "model": "m", "week": "2026-11-02", "index": 9.09, "changed": 1,
        "unchanged": 10, "errors": 0}]}
    assert "9.09" in R.render_index_text(doc)
    assert R.render_index_csv(doc).startswith("model,week")


def test_index_trend_and_csv_injection():
    doc = {"entries": [
        {"model": "=cmd|' /C calc'!A0", "week": "2026-10-26", "index": 0.0,
         "changed": 0, "unchanged": 5, "errors": 0, "endpoint": "e",
         "probe_set_hash": "h"},
        {"model": "=cmd|' /C calc'!A0", "week": "2026-11-02", "index": 20.0,
         "changed": 1, "unchanged": 4, "errors": 0, "endpoint": "e",
         "probe_set_hash": "h"}]}
    assert "+20.00 vs 2026-10-26" in R.render_index_text(doc)
    csv = R.render_index_csv(doc)
    assert all(not ln.startswith("=") for ln in csv.splitlines())
    assert "'=cmd" in csv


# ---------------- hash-chained history ----------------

def _rec(**kw):
    return dict({"at": "t", "model": "m", "outcome": "ok", "index": 0.0},
                **kw)


def test_history_chain_verifies_and_detects_tampering(tmp_path):
    p = tmp_path / "h.jsonl"
    for i in range(4):
        H.append(p, _rec(index=float(i)))
    assert H.verify(p)["ok"] and H.verify(p)["count"] == 4
    lines = p.read_text().splitlines()
    # edit a middle record
    edited = lines[:]
    edited[1] = edited[1].replace('"index":1.0', '"index":0.0')
    p.write_text("\n".join(edited) + "\n")
    assert not H.verify(p)["ok"]
    # delete a middle record
    p.write_text("\n".join([lines[0], lines[2], lines[3]]) + "\n")
    v = H.verify(p)
    assert not v["ok"] and any("broken link" in x for x in v["problems"])
    # swap order
    p.write_text("\n".join([lines[0], lines[2], lines[1], lines[3]]) + "\n")
    assert not H.verify(p)["ok"]


def test_history_refuses_to_append_to_a_broken_chain(tmp_path):
    p = tmp_path / "h.jsonl"
    H.append(p, _rec())
    p.write_text(p.read_text().replace('"model":"m"', '"model":"x"'))
    with pytest.raises(H.HistoryError):
        H.append(p, _rec())
    p.write_text("not json\n")
    assert not H.verify(p)["ok"]
    with pytest.raises(H.HistoryError):
        H.append(p, _rec())


def test_history_concurrent_appends_keep_a_valid_chain(tmp_path):
    p = tmp_path / "h.jsonl"
    errs = []

    def work():
        try:
            for _ in range(5):
                H.append(p, _rec())
        except Exception as e:  # pragma: no cover
            errs.append(e)
    ts = [threading.Thread(target=work) for _ in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errs
    v = H.verify(p)
    assert v["ok"] and v["count"] == 20


def test_history_file_is_owner_only_and_ascii(tmp_path):
    p = tmp_path / "h.jsonl"
    H.append(p, _rec(model="café ‮\x1b"))
    assert (p.stat().st_mode & 0o777) == 0o600
    p.read_bytes().decode("ascii")  # \u escapes, nothing raw


# ---------------- end to end ----------------

def _argv(tmp, srv, cmd, *extra):
    return [cmd, "--probes", str(tmp / "p.json"), "--endpoint", srv.endpoint,
            "--model", "m1", *extra]


def _cycle(tmp_path, capsys, drift, fmt_args=()):
    (tmp_path / "p.json").write_text(json.dumps(EXAMPLE_PROBES))
    phase = {"n": "base"}

    def responder(prompt, n):
        out = BASE_OUTPUTS[prompt]
        if phase["n"] == "check" and drift and out == "42":
            return "43"
        return out

    with ScriptServer(responder) as srv:
        assert main(_argv(tmp_path, srv, "baseline", "--baseline",
                          str(tmp_path / "b.json"), "--force")) == 0
        phase["n"] = "check"
        capsys.readouterr()
        code = main(_argv(
            tmp_path, srv, "check", "--baseline", str(tmp_path / "b.json"),
            "--run-file", str(tmp_path / "r.json"), "--index-file",
            str(tmp_path / "i.json"), "--history-file",
            str(tmp_path / "h.jsonl"), *fmt_args))
    return code, capsys.readouterr()


def test_every_check_is_in_the_history_alert_then_clean(tmp_path, capsys):
    code, _ = _cycle(tmp_path, capsys, drift=True)
    assert code == 1
    code2, _ = _cycle(tmp_path, capsys, drift=False)
    assert code2 == 0
    recs = H.read(tmp_path / "h.jsonl")
    assert [r["outcome"] for r in recs] == ["alert", "ok"]
    assert recs[0]["alert"] is True and recs[0]["changed"] == 1
    assert recs[1]["seq"] == 2 and recs[1]["prev"] == recs[0]["hash"]
    assert H.verify(tmp_path / "h.jsonl")["ok"]


def test_no_verdict_check_is_recorded_not_skipped(tmp_path, capsys):
    (tmp_path / "p.json").write_text(json.dumps(EXAMPLE_PROBES))
    ok = {"on": True}

    def responder(prompt, n):
        if ok["on"]:
            return BASE_OUTPUTS[prompt]
        return {"status": 500, "body": {"error": "down"}}

    with ScriptServer(responder) as srv:
        assert main(_argv(tmp_path, srv, "baseline", "--baseline",
                          str(tmp_path / "b.json"))) == 0
        ok["on"] = False
        code = main(_argv(tmp_path, srv, "check", "--baseline",
                          str(tmp_path / "b.json"), "--run-file",
                          str(tmp_path / "r.json"), "--index-file",
                          str(tmp_path / "i.json"), "--history-file",
                          str(tmp_path / "h.jsonl")))
    assert code == 2
    (rec,) = H.read(tmp_path / "h.jsonl")
    assert rec["outcome"] == "no-verdict" and rec["index"] is None


def test_no_history_flag_and_history_command(tmp_path, capsys):
    code, _ = _cycle(tmp_path, capsys, True, ("--no-history",))
    assert code == 1 and not (tmp_path / "h.jsonl").exists()
    code, _ = _cycle(tmp_path, capsys, True)
    capsys.readouterr()
    assert main(["history", "--history-file", str(tmp_path / "h.jsonl"),
                 "--verify"]) == 0
    out = capsys.readouterr().out
    assert "alert" in out and "chain: OK" in out
    (tmp_path / "h.jsonl").write_text(
        (tmp_path / "h.jsonl").read_text().replace("alert", "okay!"))
    assert main(["history", "--history-file", str(tmp_path / "h.jsonl"),
                 "--verify"]) == 2
    assert "BROKEN" in capsys.readouterr().out


def test_broken_history_never_swallows_the_verdict(tmp_path, capsys):
    (tmp_path / "h.jsonl").write_text("garbage\n")
    code, out = _cycle(tmp_path, capsys, True)       # drift: stays exit 1
    assert code == 1
    assert "DRIFT ALERT" in out.out and "history" in out.err
    code, out = _cycle(tmp_path, capsys, False)      # clean: exit 2
    assert code == 2
    assert "no drift alert" in out.out and "history" in out.err


def test_markdown_junit_and_json_formats(tmp_path, capsys):
    code, out = _cycle(tmp_path, capsys, True, ("--format", "markdown"))
    assert code == 1
    assert out.out.startswith("### modeldrift: DRIFT ALERT")
    assert "| `math-1` | CHANGED |" in out.out
    code, out = _cycle(tmp_path, capsys, True, ("--format", "junit"))
    root = ET.fromstring(out.out)
    assert root.tag == "testsuite" and root.get("failures") == "1"
    assert root.get("tests") == "11"
    assert code == 1
    capsys.readouterr()
    assert main(["report", "--probes", str(tmp_path / "p.json"),
                 "--baseline", str(tmp_path / "b.json"), "--run-file",
                 str(tmp_path / "r.json"), "--format", "junit"]) == 0
    ET.fromstring(capsys.readouterr().out)


def test_json_and_format_conflict_is_refused(tmp_path, capsys):
    code, out = _cycle(tmp_path, capsys, False, ("--json", "--format", "junit"))
    assert code == 2 and "conflict" in out.err


def test_json_output_carries_surfaces(tmp_path, capsys):
    _, out = _cycle(tmp_path, capsys, True, ("--json",))
    doc = json.loads(out.out)
    s = {r["surface"]: r for r in doc["surfaces"]}
    assert s["math"]["changed"] == 1 and s["json"]["comparable"] == 2


# ---------------- formats vs hostile model output ----------------

HOSTILE = ("@everyone #1 [x](http://evil) <img src=x onerror=1> | |\n"
           "```\n\x1b]0;pwn\x07‮\ud800 ]]> &amp; \x00")


def _comp(detail=HOSTILE):
    return [{"probe_id": "evil|id", "verdict": "CHANGED", "detail": detail,
             "diff": [detail, "-a", "+b"], "baseline": "a", "current": "b"},
            {"probe_id": "e-1", "verdict": "ERROR", "detail": detail},
            {"probe_id": "u-1", "verdict": "UNSTABLE", "detail": detail},
            {"probe_id": "ok-1", "verdict": "UNCHANGED", "detail": "fine"}]


def test_markdown_cannot_ping_link_or_break_tables():
    import re
    md = F.render_markdown("m", "e", INFO, _comp(), 0.0, "h" * 64)
    assert "\x1b" not in md and "\u202e" not in md
    # Everything untrusted sits inside inline code spans, where GFM
    # does not interpret mentions, links, autolinks or HTML.
    outside = re.sub(r"`[^`\n]*`", "", md)
    for risky in ("@", "<", "](", "http", "www.", "#1"):
        assert risky not in outside.replace("### modeldrift", "")
    for line in md.splitlines():
        if line.startswith("| `evil"):
            assert "\n" not in line
            assert line.replace("\\|", "").count("|") == 4


def test_markdown_empty_and_backtick_text_is_safe():
    md = F.render_markdown("`; rm", "", INFO, [
        {"probe_id": "a", "verdict": "UNCHANGED", "detail": ""}], 0.0, "h")
    assert "``" not in md.replace("`; rm", "").replace("`'; rm`", "")


def test_junit_is_always_wellformed():
    xml = F.render_junit("m\x00<&>\"'", "e", INFO, _comp(), 0.0, "h" * 64)
    root = ET.fromstring(xml)
    assert root.get("failures") == "1" and root.get("errors") == "1"
    assert root.get("skipped") == "1"
    assert "\x1b" not in xml


def test_surface_grouping():
    assert F.surface_of("json-2") == "json"
    assert F.surface_of("123") == "123"
    assert F.surface_of("Math_07") == "math"
    rows = F.surfaces(_comp())
    assert {r["surface"] for r in rows} == {"evil|id", "e", "u", "ok"}


# ---------------- status / baseline age ----------------

def test_status_reports_age_and_warns(tmp_path, capsys):
    _cycle(tmp_path, capsys, True)
    capsys.readouterr()
    b = json.loads((tmp_path / "b.json").read_text())
    b["created_at"] = "2020-01-01T00:00:00Z"
    (tmp_path / "b.json").write_text(json.dumps(b))
    assert main(["status", "--baseline", str(tmp_path / "b.json"),
                 "--run-file", str(tmp_path / "r.json"), "--history-file",
                 str(tmp_path / "h.jsonl"), "--max-baseline-age-days", "30",
                 "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["baseline_age_days"] > 1000
    assert any("old" in w for w in doc["warnings"])
    assert doc["history"]["chain_ok"] and doc["last_check"]["outcome"] == "alert"


def test_check_warns_on_stale_baseline_but_still_judges(tmp_path, capsys):
    code, out = _cycle(tmp_path, capsys, False,
                       ("--max-baseline-age-days", "0.000000001"))
    assert code == 0
    assert "day(s) old" in out.err


# ---------------- portability ----------------

def test_lock_fallback_without_fcntl(tmp_path, monkeypatch):
    """The non-POSIX lock path (Windows) works when fcntl is absent."""
    monkeypatch.setattr(fsio, "fcntl", None)
    p = tmp_path / "x.json"
    with fsio.file_lock(p):
        assert (tmp_path / "x.json.lock").exists()
    assert not (tmp_path / "x.json.lock").exists()
    H.append(tmp_path / "h.jsonl", _rec())
    assert H.verify(tmp_path / "h.jsonl")["ok"]


# ---------------- pass B ----------------

def test_header_drip_is_abandoned_too():
    """Headers that never finish must not hang the run either."""
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", 0))
    s.listen(5)
    stop = threading.Event()

    def run():
        s.settimeout(0.2)
        while not stop.is_set():
            try:
                c, _ = s.accept()
            except OSError:
                continue
            try:
                c.recv(65536)
                for ch in b"HTTP/1.1 200 OK\r\nX-A: " + b"a" * 1000:
                    c.sendall(bytes([ch]))
                    time.sleep(0.2)
                    if stop.is_set():
                        break
            except OSError:
                pass
            finally:
                c.close()
    threading.Thread(target=run, daemon=True).start()
    try:
        c = OpenAIClient(f"http://127.0.0.1:{s.getsockname()[1]}/v1",
                         timeout=1, retries=0)
        t0 = time.monotonic()
        with pytest.raises(EndpointError, match="not completed within"):
            c.complete("m", "hi", 0, 8)
        assert time.monotonic() - t0 < 5
    finally:
        stop.set()


def test_retry_sleep_never_outlasts_the_deadline():
    slept = []
    with ScriptServer(lambda p, n: {"status": 429,
                                    "headers": {"Retry-After": "30"},
                                    "body": "{}"}) as srv:
        c = OpenAIClient(srv.endpoint, timeout=5, retries=2,
                         sleep=slept.append)
        c.set_deadline(2)
        with pytest.raises(EndpointError):
            c.complete("m", "hi", 0, 8)
    assert slept and max(slept) <= 2.0


def test_baseline_is_recorded_in_history_and_status_skips_it(
        tmp_path, capsys):
    (tmp_path / "p.json").write_text(json.dumps(EXAMPLE_PROBES))
    with ScriptServer(lambda p, n: BASE_OUTPUTS[p]) as srv:
        assert main(_argv(tmp_path, srv, "baseline", "--baseline",
                          str(tmp_path / "b.json"), "--history-file",
                          str(tmp_path / "h.jsonl"))) == 0
        assert main(_argv(tmp_path, srv, "baseline", "--baseline",
                          str(tmp_path / "b.json"), "--history-file",
                          str(tmp_path / "h.jsonl"), "--force")) == 0
        assert main(_argv(tmp_path, srv, "baseline", "--baseline",
                          str(tmp_path / "b2.json"), "--history-file",
                          str(tmp_path / "h.jsonl"), "--no-history")) == 0
    recs = H.read(tmp_path / "h.jsonl")
    assert [(r["outcome"], r["forced"]) for r in recs] == [
        ("baseline", False), ("baseline", True)]
    capsys.readouterr()
    assert main(["history", "--history-file", str(tmp_path / "h.jsonl")]) == 0
    assert "baseline recorded (11 probes, forced)" in capsys.readouterr().out
    assert main(["status", "--baseline", str(tmp_path / "b.json"),
                 "--run-file", str(tmp_path / "r.json"), "--history-file",
                 str(tmp_path / "h.jsonl"), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["last_check"] is None


def test_status_dead_mans_switch(tmp_path, capsys):
    _cycle(tmp_path, capsys, False)
    capsys.readouterr()
    common = ["status", "--baseline", str(tmp_path / "b.json"),
              "--run-file", str(tmp_path / "r.json"), "--history-file",
              str(tmp_path / "h.jsonl")]
    assert main(common + ["--max-check-age-days", "1"]) == 0   # fresh
    # age the only check record by rewriting history 3 days back
    recs = H.read(tmp_path / "h.jsonl")
    old = recs[0]["at"].replace(recs[0]["at"][:10], "2020-01-01")
    (tmp_path / "h.jsonl").unlink()
    H.append(tmp_path / "h.jsonl", dict(recs[0], at=old))
    capsys.readouterr()
    assert main(common + ["--max-check-age-days", "1"]) == 1
    assert "scheduled job" in capsys.readouterr().out
    # nothing recorded at all -> also stale, never silently fine
    (tmp_path / "h.jsonl").unlink()
    (tmp_path / "r.json").unlink()
    assert main(common + ["--max-check-age-days", "1"]) == 1
    assert main(common + ["--max-check-age-days", "0"]) == 2
    assert main(common + ["--max-check-age-days", "nan"]) == 2


def test_damaged_stored_files_give_an_error_not_a_traceback(tmp_path, capsys):
    (tmp_path / "i.json").write_text(json.dumps({"entries": [
        {"model": {"x": 1}, "week": [], "index": "high"}]}))
    assert main(["index", "--index-file", str(tmp_path / "i.json")]) == 2
    assert "unexpected shape" in capsys.readouterr().err
    (tmp_path / "h.jsonl").write_text(json.dumps(
        {"seq": 1, "index": [1], "hash": 5}) + "\n")
    assert main(["history", "--history-file",
                 str(tmp_path / "h.jsonl")]) == 2
