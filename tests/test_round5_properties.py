"""Round 5 property-based tests (need `pip install hypothesis`; skipped without it).

Deterministic (derandomize) so a CI run is reproducible. Mock only.
"""

import math
import unicodedata
import xml.etree.ElementTree as ET
from fractions import Fraction

import pytest

pytest.importorskip("hypothesis")
from hypothesis import HealthCheck, given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

from modeldrift import compare as C  # noqa: E402
from modeldrift import formats as F  # noqa: E402
from modeldrift import history as H  # noqa: E402
from modeldrift.textsafe import safe_text  # noqa: E402
from test_round5 import _parse_prom  # noqa: E402

def _exact_cdf(k, n, p):
    p = Fraction(p).limit_denominator(10 ** 9)
    return sum(Fraction(math.comb(n, i)) * p ** i
               * (1 - p) ** (n - i) for i in range(0, min(k, n) + 1))


SLOW = settings(max_examples=60, deadline=None, derandomize=True,
                suppress_health_check=[HealthCheck.function_scoped_fixture])


@SLOW
@given(model=st.text(max_size=60), pid=st.text(min_size=1, max_size=40))
def test_prometheus_labels_never_break_the_format(model, pid):
    info = {"index": None, "index_raw": None, "changed": 0, "unchanged": 0,
            "errors": 1, "total": 1, "comparable": 0,
            "ci_low": None, "ci_high": None}
    comps = [{"probe_id": pid, "verdict": "ERROR", "detail": "x"}]
    samples = _parse_prom(F.render_prometheus(model, "e", info, comps,
                                              0.0, "ab" * 32))
    assert samples[0][0] == "modeldrift_alert" and samples[0][2] == 0.0
    names = {s[0] for s in samples}
    assert "modeldrift_drift_index" not in names  # n/a is omitted, not NaN


@SLOW
@given(detail=st.text(max_size=80), diff=st.lists(st.text(max_size=40),
                                                  max_size=5),
       model=st.text(max_size=30), pid=st.text(min_size=1, max_size=20))
def test_junit_is_always_well_formed_xml(detail, diff, model, pid):
    comps = [{"probe_id": pid, "verdict": v, "detail": detail, "diff": diff}
             for v in ("CHANGED", "ERROR", "UNSTABLE", "UNCHANGED")]
    info = {"index": 10.0, "index_raw": 10.0, "changed": 1, "unchanged": 1,
            "errors": 1, "total": 4, "comparable": 2,
            "ci_low": 1.0, "ci_high": 50.0}
    root = ET.fromstring(F.render_junit(model, "e", info, comps, 0.0, "a" * 64)
                         .encode("utf-8"))
    assert root.tag == "testsuite" and len(root.findall("testcase")) == 4


@SLOW
@given(st.text())
def test_safe_text_output_is_clean_encodable_and_idempotent(s):
    out = safe_text(s)
    out.encode("utf-8")  # lone surrogates would raise here
    assert safe_text(out) == out
    for ch in out:
        if ch not in "\n\t":
            assert unicodedata.category(ch) not in {"Cc", "Cf", "Cs", "Co",
                                                    "Zl", "Zp"}


@SLOW
@given(n=st.integers(1, 60), k=st.integers(0, 60),
       num=st.integers(1, 99))
def test_binom_cdf_matches_exact_rational_arithmetic(n, k, num):
    p = num / 100
    if k >= n:
        assert C.binom_cdf(k, n, p) == 1.0
    else:
        assert C.binom_cdf(k, n, p) == pytest.approx(
            float(_exact_cdf(k, n, p)), abs=1e-12)


@SLOW
@given(n=st.integers(1, 200), data=st.data())
def test_wilson_interval_properties(n, data):
    k = data.draw(st.integers(0, n))
    lo, hi = C.wilson_interval(k, n)
    assert 0.0 <= lo <= k / n <= hi <= 1.0
    if k < n:
        lo2, hi2 = C.wilson_interval(k + 1, n)
        assert lo2 >= lo and hi2 >= hi   # monotone in k
    lo_b, hi_b = C.wilson_interval(k * 2, n * 2)
    assert (hi_b - lo_b) <= (hi - lo) + 1e-12   # more data, tighter


@SLOW
@given(st.lists(st.sampled_from(["CHANGED", "UNCHANGED", "ERROR", "UNSTABLE",
                                 "UNCONFIRMED"]), max_size=30))
def test_index_ignores_excluded_verdicts(verdicts):
    comps = [{"probe_id": f"p{i}", "verdict": v} for i, v in enumerate(verdicts)]
    info = C.compute_index(comps)
    ch, un = verdicts.count("CHANGED"), verdicts.count("UNCHANGED")
    assert info["comparable"] == ch + un
    if ch + un == 0:
        assert info["index"] is None
    else:
        assert info["index_raw"] == pytest.approx(100 * ch / (ch + un))
        assert info["ci_low"] <= info["index"] <= info["ci_high"]


@SLOW
@given(pos=st.integers(0, 10_000), flip=st.integers(1, 255))
def test_any_single_byte_change_in_history_is_detected(tmp_path_factory,
                                                       pos, flip):
    d = tmp_path_factory.mktemp("h")
    p = d / "h.jsonl"
    for i in range(3):
        H.append(p, {"at": "t", "model": "m", "outcome": "ok", "index": i})
    data = bytearray(p.read_bytes())
    i = pos % len(data)
    data[i] ^= flip
    p.write_bytes(bytes(data))
    v = H.verify(p)
    # A flipped byte may turn a '\n' into something else, break JSON
    # or change a value: in every case the chain must NOT verify OK
    # unless the flip landed on insignificant whitespace that the
    # canonical form ignores (there is none in the canonical format).
    assert not v["ok"]
