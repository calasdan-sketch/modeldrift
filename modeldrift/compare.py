"""Deterministic comparison and the weekly drift index.

No paid embedding API, no model calls: exact match, normalized text
similarity (difflib, with a token-Jaccard fallback for very long
outputs), substring containment, and structured JSON field match.

Verdicts per probe: UNCHANGED, CHANGED, UNSTABLE, or ERROR.
ERROR means the run produced no output for the probe (endpoint
failure) — errors are never drift and never count toward the
index. UNSTABLE means the probe's own samples disagreed with each
other (provider noise, not provider drift) — unstable probes are
also excluded from the index and reported loudly. A probe that
cannot reproduce itself cannot prove drift; crying wolf on noise
is the fastest way to destroy trust in the gate.

THE WEEKLY DRIFT INDEX (June's one-number design, defined precisely):
    index = 100 * (probes CHANGED) / (probes CHANGED + probes UNCHANGED)
Errors are excluded from the denominator and reported separately.
Range 0-100; higher means more drift. If no probe produced a
comparable pair, the index is None (undefined) — never 0, because
0 would claim "no drift" when nothing was actually measured.
"""

from __future__ import annotations

import difflib
import json
import math
import re

WS = re.compile(r"\s+")
LONG_OUTPUT_CHARS = 20000
# Between this and LONG_OUTPUT_CHARS the character-level ratio is
# quadratic and slow (measured ~3.5 s per pair at 9k chars, ~17 s
# at 20k — and the medoid/confirmation paths compare many pairs),
# so similarity switches to the same ratio computed over WORDS
# (sequence-aware, ~1000x cheaper). Short outputs are unchanged.
MID_OUTPUT_CHARS = 5000
DIFF_LINES_MAX = 30
SNIPPET_CHARS = 500


def normalize(text: str) -> str:
    """Strip and collapse all whitespace runs to single spaces."""
    return WS.sub(" ", text).strip()


def _token_jaccard(a: str, b: str) -> float:
    set_a, set_b = set(a.split()), set(b.split())
    if not set_a and not set_b:
        return 1.0
    if not set_a or not set_b:
        return 0.0
    return len(set_a & set_b) / len(set_a | set_b)


def similarity(a: str, b: str) -> float:
    """Normalized similarity in [0, 1].

    difflib ratio on normalized text (autojunk off, so short model
    outputs are judged fairly). Very long outputs fall back to
    token Jaccard to avoid difflib's quadratic cost; the fallback
    is noted in the probe detail.
    """
    norm_a, norm_b = normalize(a), normalize(b)
    if norm_a == norm_b:
        return 1.0
    if not norm_a or not norm_b:
        return 0.0
    longest = max(len(norm_a), len(norm_b))
    if longest > LONG_OUTPUT_CHARS:
        return _token_jaccard(norm_a, norm_b)
    if longest > MID_OUTPUT_CHARS:
        return difflib.SequenceMatcher(
            None, norm_a.split(), norm_b.split(), autojunk=False).ratio()
    return difflib.SequenceMatcher(None, norm_a, norm_b, autojunk=False).ratio()


def loads_json(text: str):
    """json.loads that reports pathological nesting as a normal
    JSONDecodeError. A model (or a hostile endpoint) can return
    "[[[[...": the stock parser raises RecursionError, which used to
    crash `check` outright. Deep nesting is just "not usable JSON"."""
    try:
        return json.loads(text)
    except RecursionError:
        raise json.JSONDecodeError("JSON nested too deeply", "", 0)


def _strip_json_fence(text: str) -> str:
    """Strip a surrounding ```json / ``` fence, if present.

    Models often wrap JSON in a markdown fence even when told
    "JSON only". The fence is formatting, not content: stripping
    it before json.loads (on baseline, current, and stability
    paths alike) stops a formatting habit being scored as drift.
    Plain text passes through unchanged.
    """
    stripped = text.strip()
    if not stripped.startswith("```"):
        return text
    lines = stripped.splitlines()
    if len(lines) < 2:
        return text
    body = "\n".join(lines[1:])
    if body.rstrip().endswith("```"):
        body = body.rstrip()
        body = body[: body.rfind("```")].rstrip()
    return body


def _casefold(text: str) -> str:
    """Normalize then case-fold: contains matching is case-blind."""
    return normalize(text).casefold()


def _diff_lines(old: str, new: str) -> list[str]:
    """Unified diff of old vs new, capped; empty when identical."""
    if normalize(old) == normalize(new):
        return []
    diff = list(
        difflib.unified_diff(
            old.splitlines(), new.splitlines(),
            fromfile="baseline", tofile="current", lineterm="",
        )
    )
    return diff[:DIFF_LINES_MAX]


def _snippet(text: str) -> str:
    if len(text) <= SNIPPET_CHARS:
        return text
    return text[:SNIPPET_CHARS] + f"... [truncated, {len(text)} chars total]"


def compare_probe(probe: dict, baseline_output: str,
                  run_entry: dict) -> dict:
    """Compare one probe's baseline output against a run entry.

    run_entry is {"probe_id", "output"} or {"probe_id", "error"}.
    Returns a verdict dict with similarity, detail, and diff.
    """
    pid = probe["id"]
    if "error" in run_entry:
        return {
            "probe_id": pid, "verdict": "ERROR",
            "similarity": None, "detail": run_entry["error"], "diff": [],
            "baseline": _snippet(baseline_output), "current": None,
        }
    if run_entry.get("stable") is False:
        samples = run_entry.get("samples") or []
        detail = (
            f"samples disagree ({len(samples)} samples, no majority "
            "consensus) — model noise, not drift (excluded from index)"
        )
        return {
            "probe_id": pid, "verdict": "UNSTABLE",
            "similarity": None, "detail": detail, "diff": [],
            "baseline": _snippet(baseline_output),
            "current": _snippet(samples[0]) if samples else None,
        }
    current = run_entry["output"]
    match = probe["match"]
    mtype = match["type"]
    sim = similarity(baseline_output, current)
    long_fallback = (
        len(normalize(baseline_output)) > LONG_OUTPUT_CHARS
        or len(normalize(current)) > LONG_OUTPUT_CHARS
    )
    detail = ""
    if mtype == "exact":
        changed = normalize(baseline_output) != normalize(current)
        detail = "exact output differs" if changed else "exact output matches"
    elif mtype == "similarity":
        threshold = match["threshold"]
        changed = sim < threshold
        detail = (
            f"similarity {sim:.3f} vs threshold {threshold:.2f}"
            + (" (token-Jaccard fallback: long output)" if long_fallback else "")
        )
    elif mtype == "contains":
        value = _casefold(match["value"])
        changed = value not in _casefold(current)
        detail = (
            f"expected substring {match['value']!r} "
            + ("missing from output" if changed else "present in output")
        )
    elif mtype == "not_contains":
        # Absolute rule, not comparative: the output must not contain
        # the forbidden substring, regardless of the baseline. The
        # baseline command refuses a baseline that already contains
        # it (misconfigured probe), so a CHANGED here is a real flip
        # from clean to violating.
        value = _casefold(match["value"])
        changed = value in _casefold(current)
        detail = (
            f"forbidden substring {value!r} "
            + ("present in output" if changed else "absent from output")
        )
    elif mtype == "fields":
        changed, detail = _compare_fields(probe, baseline_output, current, sim)
    else:  # pragma: no cover — validation forbids this
        raise ValueError(f"unknown match type {mtype!r}")
    dissent = run_entry.get("dissent", 0) or 0
    samples_n = len(run_entry.get("samples") or [])
    if dissent:
        if samples_n:
            detail += (
                f" ({dissent} of {samples_n} sample(s) dissented from "
                "the majority consensus)"
            )
        else:
            detail += (
                f" ({dissent} sample(s) dissented from the majority "
                "consensus)"
            )
    attempt_errors = run_entry.get("attempt_errors") or []
    if attempt_errors:
        detail += (
            f" ({len(attempt_errors)} attempt(s) errored; "
            "consensus from successful samples)"
        )
    return {
        "probe_id": pid,
        "verdict": "CHANGED" if changed else "UNCHANGED",
        "similarity": round(sim, 4),
        "detail": detail,
        "diff": _diff_lines(baseline_output, current) if changed else [],
        "baseline": _snippet(baseline_output),
        "current": _snippet(current),
    }


def _compare_fields(probe: dict, baseline_output: str, current: str,
                    sim: float) -> tuple[bool, str]:
    """Compare named JSON fields. Returns (changed, detail)."""
    match = probe["match"]
    try:
        base_doc = loads_json(_strip_json_fence(baseline_output))
    except json.JSONDecodeError:
        return True, "baseline output is not valid JSON (fields probe)"
    try:
        cur_doc = loads_json(_strip_json_fence(current))
    except json.JSONDecodeError:
        return True, "current output is not valid JSON (fields probe)"
    if not isinstance(base_doc, dict) or not isinstance(cur_doc, dict):
        return True, "fields probe requires JSON objects on both sides"
    problems = []
    for field, rule in match["fields"].items():
        if field not in cur_doc:
            problems.append(f"field {field!r} missing from current output")
            continue
        base_val, cur_val = base_doc.get(field), cur_doc[field]
        if rule == "exact":
            if isinstance(base_val, str) and isinstance(cur_val, str):
                ok = normalize(base_val) == normalize(cur_val)
            else:
                ok = base_val == cur_val
            if not ok:
                problems.append(
                    f"field {field!r}: {base_val!r} -> {cur_val!r}"
                )
        else:  # similarity on stringified values
            # Threshold is only present in the normalized match when
            # a similarity field rule exists (see probes.py); fall
            # back to the default for hand-built probe dicts.
            threshold = match.get("threshold", 0.90)
            field_sim = similarity(str(base_val), str(cur_val))
            if field_sim < threshold:
                problems.append(
                    f"field {field!r} similarity {field_sim:.3f} "
                    f"below {threshold:.2f}"
                )
    if problems:
        return True, "; ".join(problems)
    return False, f"all {len(match['fields'])} field(s) match"


def _fields_key(probe: dict, sample: str):
    """Grouping key for a fields-probe sample: the required fields'
    values (normalized for strings). Non-object JSON / non-JSON
    samples group by their raw normalized text, so they can only
    join a majority with an identical sample."""
    try:
        doc = loads_json(_strip_json_fence(sample))
    except json.JSONDecodeError:
        return ("__raw__", normalize(sample))
    if not isinstance(doc, dict):
        return ("__raw__", normalize(sample))
    key = []
    for field in probe["match"]["fields"]:
        if field not in doc:
            key.append((field, "__missing__"))
        elif isinstance(doc[field], str):
            key.append((field, normalize(doc[field])))
        else:
            key.append((field, json.dumps(doc[field], sort_keys=True)))
    return tuple(key)


def _majority_consensus(probe: dict, samples: list[str]):
    """Majority consensus of a probe's samples.

    Returns (consensus_index, dissent_count) or (None, dissent)
    when no strict majority exists. "Majority" is judged by the
    probe's own match rule, so each type defines its own bar:
    exact → the modal normalized output; fields → the modal
    field-set; contains/not_contains → the majority presence
    value (the consensus sample is the first sample exhibiting
    it); similarity → the medoid (highest mean similarity to the
    others), stable only when a strict majority of samples lie
    within threshold of it. One sample trivially has a majority.
    A strict majority (> half) is required: a 1-1 tie, or three
    samples all different, is no consensus at all — UNSTABLE,
    never a coin flip. Partial drift is the reason this exists:
    under first-sample consensus, [42, 43, 43] was scored by its
    first sample alone; under majority consensus it is CHANGED,
    and [43, 42, 42] is UNCHANGED with a dissent note.
    """
    n = len(samples)
    if n == 0:
        return None, 0
    if n == 1:
        return 0, 0
    match = probe["match"]
    mtype = match["type"]
    if mtype in ("exact", "fields"):
        key_fn = (lambda s: normalize(s)) if mtype == "exact" \
            else (lambda s: _fields_key(probe, s))
        groups: dict = {}
        for i, s in enumerate(samples):
            groups.setdefault(key_fn(s), []).append(i)
        best = max(groups.values(), key=len)
        if len(best) * 2 > n:
            return best[0], n - len(best)
        return None, n - len(best)
    if mtype in ("contains", "not_contains"):
        value = _casefold(match["value"])
        present = [value in _casefold(s) for s in samples]
        n_present = sum(present)
        if n_present * 2 > n:
            majority_value = True
        elif (n - n_present) * 2 > n:
            majority_value = False
        else:
            return None, min(n_present, n - n_present)
        idx = present.index(majority_value)
        dissent = sum(1 for p in present if p != majority_value)
        return idx, dissent
    if mtype == "similarity":
        threshold = match["threshold"]
        # Medoid: highest mean similarity to the other samples.
        # Ties break to the earliest sample (deterministic).
        best_idx, best_mean = 0, -1.0
        for i, s in enumerate(samples):
            others = [o for j, o in enumerate(samples) if j != i]
            mean_sim = sum(similarity(s, o) for o in others) / len(others)
            if mean_sim > best_mean:
                best_idx, best_mean = i, mean_sim
        within = sum(
            1 for s in samples
            if similarity(samples[best_idx], s) >= threshold
        )
        if within * 2 > n:
            return best_idx, n - within
        return None, n - within
    return 0, 0  # pragma: no cover — validation forbids this


def _samples_agree(probe: dict, samples: list[str]) -> bool:
    """True when a strict majority consensus exists (see
    _majority_consensus). Kept for callers that only need the
    stable/unstable boolean; resolve_run_entry carries the full
    consensus (output + dissent count)."""
    idx, _ = _majority_consensus(probe, samples)
    return idx is not None


def resolve_run_entry(probe: dict, raw: dict) -> dict:
    """Map a raw run entry to a resolved entry for comparison.

    Raw entries come from run_probes: {"probe_id", "samples": [...],
    "errors": [...]}. Legacy v1 entries ({"probe_id", "output"} or
    {"probe_id", "error"}) resolve unchanged (stable by default).
    A resolved entry is {"probe_id", "output", "samples", "stable",
    "dissent", "attempt_errors"} or {"probe_id", "error"} when no
    sample succeeded. Consensus is the MAJORITY sample (see
    _majority_consensus); no majority means stable=False and the
    probe compares as UNSTABLE. The consensus sample's fingerprint
    and output length ride along when the raw entry carries them
    (see client.run_probes).
    """
    pid = probe["id"]
    if "error" in raw:
        return {"probe_id": pid, "error": raw["error"]}
    if "samples" not in raw:
        # Legacy v1 entry: single output, stable by definition.
        return {"probe_id": pid, "output": raw["output"]}
    samples = raw.get("samples") or []
    errors = raw.get("errors") or []
    if not samples:
        detail = errors[0] if errors else "probe produced no samples"
        return {"probe_id": pid, "error": detail}
    idx, dissent = _majority_consensus(probe, samples)
    resolved = {
        "probe_id": pid,
        "output": samples[idx] if idx is not None else samples[0],
        "samples": samples,
        "stable": idx is not None,
        "dissent": dissent,
    }
    if idx is not None:
        fingerprints = raw.get("fingerprints") or []
        if idx < len(fingerprints) and fingerprints[idx]:
            resolved["system_fingerprint"] = fingerprints[idx]
        lengths = raw.get("output_lengths") or []
        if idx < len(lengths):
            resolved["output_length"] = lengths[idx]
        models = raw.get("resolved_models") or []
        if idx < len(models) and models[idx]:
            resolved["resolved_model"] = models[idx]
        finishes = raw.get("finish_reasons") or []
        if idx < len(finishes) and finishes[idx]:
            resolved["finish_reason"] = finishes[idx]
    if errors:
        resolved["attempt_errors"] = errors
    return resolved


def resolve_run_entries(probes: list[dict],
                        raw_results: list[dict]) -> list[dict]:
    """Resolve every raw run entry against its probe definition."""
    by_id = {r["probe_id"]: r for r in raw_results}
    out = []
    for probe in probes:
        raw = by_id.get(probe["id"])
        if raw is None:
            out.append({"probe_id": probe["id"], "error": "probe was not run"})
        else:
            out.append(resolve_run_entry(probe, raw))
    return out


def compare_all(probes: list[dict], baseline_results: list[dict],
                run_results: list[dict]) -> list[dict]:
    """Compare every baseline probe against the run, by probe id.

    A baseline probe missing from the run is an ERROR (not run),
    never silently skipped.
    """
    baseline_by_id = {r["probe_id"]: r["output"] for r in baseline_results}
    run_by_id = {r["probe_id"]: r for r in run_results}
    out = []
    for probe in probes:
        pid = probe["id"]
        if pid not in baseline_by_id:
            # Probe set changed without re-baselining (should have been
            # caught by the hash check); report as error, never drift.
            out.append({
                "probe_id": pid, "verdict": "ERROR",
                "similarity": None,
                "detail": "probe has no baseline output (re-baseline)",
                "diff": [], "baseline": None, "current": None,
            })
            continue
        entry = run_by_id.get(pid)
        if entry is None:
            entry = {"probe_id": pid, "error": "probe was not run"}
        out.append(compare_probe(probe, baseline_by_id[pid], entry))
    return out


def compute_index(comparisons: list[dict]) -> dict:
    """Weekly drift index + counts. See module docstring for the rule.

    UNSTABLE and UNCONFIRMED probes are excluded from the
    denominator exactly like ERRORs: noise is not drift, and counting it would corrupt the
    number either way (as false drift or as false stability).
    """
    changed = sum(1 for c in comparisons if c["verdict"] == "CHANGED")
    unchanged = sum(1 for c in comparisons if c["verdict"] == "UNCHANGED")
    errors = sum(1 for c in comparisons if c["verdict"] == "ERROR")
    unstable = sum(1 for c in comparisons if c["verdict"] == "UNSTABLE")
    unconfirmed = sum(
        1 for c in comparisons if c["verdict"] == "UNCONFIRMED")
    comparable = changed + unchanged
    raw_index = (100.0 * changed / comparable) if comparable else None
    ci = wilson_interval(changed, comparable)
    return {
        # "index" is rounded for display/JSON only. Alert decisions
        # MUST use "index_raw": comparing the rounded value would
        # miss real drift — 1/11 = 9.0909... rounds to 9.09, which
        # is NOT > a 9.09 threshold, while the true index is.
        # Threshold comparison is strict `>`, so a threshold of
        # 100 can never alert (the index maxes at 100) — that is
        # honest, not a bug: 100 means "alert on nothing".
        "index": round(raw_index, 2) if raw_index is not None else None,
        "index_raw": raw_index,
        "changed": changed,
        "unchanged": unchanged,
        "errors": errors,
        "unstable": unstable,
        "unconfirmed": unconfirmed,
        "total": len(comparisons),
        "comparable": comparable,
        # 95% Wilson interval on the index, in index units (0-100).
        # Treats the probes as a sample of the behaviours you care
        # about: with 11 probes, 1 changed is 9.09 with a CI that
        # spans roughly 2 to 38 — the honest width of the claim.
        "ci_low": round(100 * ci[0], 2) if ci else None,
        "ci_high": round(100 * ci[1], 2) if ci else None,
    }


def index_exceeds(index_info: dict, threshold: float) -> bool:
    """Alert test on the FULL-PRECISION index (see compute_index).

    Falls back to the rounded index for hand-built index dicts
    that lack "index_raw".
    """
    raw = index_info.get("index_raw", index_info.get("index"))
    return raw is not None and raw > threshold


# ---------------------------------------------------------------
# Statistics: interval, exact tail, confirmation test, early stop
# ---------------------------------------------------------------

def wilson_interval(k: int, n: int, z: float = 1.959964):
    """Wilson score interval for a proportion k/n, as fractions in
    [0, 1]. None when n == 0 (nothing measured, nothing to bound).
    Chosen over the normal approximation because n is small (often
    11) and k is often 0 or 1, where the normal interval is
    degenerate or leaves [0, 1]."""
    if n <= 0:
        return None
    phat = k / n
    denom = 1 + z * z / n
    centre = (phat + z * z / (2 * n)) / denom
    half = z * math.sqrt(phat * (1 - phat) / n + z * z / (4 * n * n)) / denom
    # Clamp to [0, 1] AND around phat: in floating point the k == n
    # upper bound comes out 1 ulp below 1.0 (and k == 0 lower bound 1
    # ulp above 0.0), i.e. an interval that excludes its own estimate.
    return (max(0.0, min(centre - half, phat)),
            min(1.0, max(centre + half, phat)))


def binom_cdf(k: int, n: int, p: float) -> float:
    """P(X <= k) for X ~ Binomial(n, p), exact (math.comb)."""
    if k < 0:
        return 0.0
    if k >= n:
        return 1.0
    return min(1.0, sum(
        math.comb(n, i) * p ** i * (1 - p) ** (n - i)
        for i in range(k + 1)
    ))


def sample_conforms(probe: dict, baseline_output: str, sample: str) -> bool:
    """Does ONE sample satisfy the probe's match rule against the
    baseline output? (The same rule `check` uses, applied to a
    single sample — so confirmation can never use a different
    definition of 'changed' than the verdict it is confirming.)"""
    verdict = compare_probe(
        probe, baseline_output, {"probe_id": probe["id"], "output": sample}
    )
    return verdict["verdict"] == "UNCHANGED"


def baseline_theta0(probe: dict, base_entry: dict) -> float:
    """Null-hypothesis conformity rate for the confirmation test.

    The baseline's own samples show how often the model reproduces
    its consensus (b of nb). Laplace-smoothed — (b+1)/(nb+2) — so a
    3-of-3 baseline gives 0.8, not 1.0: three agreeing samples are
    not proof of zero noise. Old baselines without samples count as
    one conforming sample."""
    out = base_entry["output"]
    samples = base_entry.get("samples") or [out]
    b = sum(1 for sm in samples if sample_conforms(probe, out, sm))
    return (b + 1) / (len(samples) + 2)


def confirmation_decision(conforming: int, n: int, theta0: float,
                          alpha: float):
    """One-sided exact binomial test. H0: the model still conforms
    to its baseline at rate >= theta0. Returns (p_value, confirmed)
    where confirmed means H0 is rejected at level alpha."""
    p_value = binom_cdf(conforming, n, theta0)
    return p_value, p_value <= alpha


def majority_decided(probe: dict, samples: list[str], planned: int) -> bool:
    """True when the verdict can no longer change, so further
    samples would be wasted money.

    A strict majority of the PLANNED samples already agree under
    the probe's own grouping rule (see _majority_consensus), so the
    consensus sample is the first member of that group whatever the
    remaining samples say. For exact / fields / contains /
    not_contains this makes early-stopped verdicts identical to
    full sampling (property-tested). similarity probes stop only
    for planned <= 3 and a normalized-identical pair, where the
    medoid is provably that pair's first sample. Only the dissent
    note is lost."""
    need = planned // 2 + 1
    if len(samples) < need:
        return False
    mtype = probe["match"]["type"]
    if mtype == "exact":
        keys: list = [normalize(x) for x in samples]
    elif mtype == "fields":
        keys = [_fields_key(probe, x) for x in samples]
    elif mtype in ("contains", "not_contains"):
        value = _casefold(probe["match"]["value"])
        keys = [value in _casefold(x) for x in samples]
    elif mtype == "similarity":
        if planned > 3:
            return False
        keys = [normalize(x) for x in samples]
    else:  # pragma: no cover
        return False
    return max(keys.count(k) for k in set(keys)) >= need
