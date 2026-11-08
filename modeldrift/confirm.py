"""Confirmation resampling: turn "looks changed" into "is changed".

A CHANGED verdict comes from only 3 samples. Providers are noisy
even at temperature 0, so some CHANGED verdicts are chance: the
baseline was recorded on a lucky draw, or two of three samples
happened to land on a rarer answer. Alerting on those teaches a
team to ignore the gate.

Confirmation spends a few extra calls ONLY on probes that came out
CHANGED. It draws `m` FRESH samples (the original samples are not
reused: they were selected for looking different, which would bias
the test) and runs a one-sided exact binomial test of "does the
model still conform to its baseline at the baseline's own rate?"
(see compare.baseline_theta0). Reject at `alpha` -> the change is
CONFIRMED and keeps alerting. Otherwise the probe becomes
UNCONFIRMED: reported loudly, excluded from the index, like
UNSTABLE.

Sequential truncation: sampling stops the moment the outcome can
no longer change (even if every remaining sample conformed the test
would still reject, or enough samples conformed that it can never
reject). The decision is identical to drawing all m samples;
the saving is real money. Fail closed: if endpoint errors leave
fewer than MIN_CONFIRM_SAMPLES usable fresh samples the probe stays
CHANGED (alerting) with an "inconclusive" note — never silently
downgraded to a pass.
"""

from __future__ import annotations

from .client import EndpointError
from .compare import (
    baseline_theta0,
    binom_cdf,
    confirmation_decision,
    sample_conforms,
)

SCOPES = ("changed", "suspect")
MIN_CONFIRM_SAMPLES = 3
MAX_CONFIRM_SAMPLES = 50
DEFAULT_ALPHA = 0.05


def max_confirm_calls(n_probes: int, m: int) -> int:
    """Worst case: every probe comes out CHANGED."""
    return n_probes * m


def confirm_probe(client, model: str, probe: dict, base_entry: dict,
                  m: int, alpha: float, call_budget: int | None = None
                  ) -> dict:
    """Run the confirmation for ONE changed probe.

    Returns {"confirmed": bool|None, "p_value", "theta0", "conforming",
    "n", "attempted", "errors", "calls"}; confirmed=None means
    inconclusive (too few usable samples).
    """
    theta0 = baseline_theta0(probe, base_entry)
    base_out = base_entry["output"]
    conforming = n = errors = attempted = 0
    outcome = None  # None until early-decided
    bound = None
    for _ in range(m):
        if call_budget is not None and attempted >= call_budget:
            break  # --max-requests reached: inconclusive, fail closed
        attempted += 1
        try:
            sample, _meta = client.complete_with_meta(
                model, probe["prompt"], probe["temperature"],
                probe["max_tokens"],
            )
        except EndpointError:
            errors += 1
            continue
        n += 1
        if sample_conforms(probe, base_out, sample):
            conforming += 1
        if errors == 0 and n < m:
            # Early decision, valid only while the design is the
            # fixed m-sample test (no errored attempts yet).
            remaining = m - n
            worst = binom_cdf(conforming + remaining, m, theta0)
            best = binom_cdf(conforming, m, theta0)
            if worst <= alpha:
                outcome, bound = True, worst   # rejects even if all the rest conform
            elif best > alpha:
                outcome, bound = False, best   # can never reject
            if outcome is not None:
                break
    if outcome is not None:
        # The p-value of the full m-sample test is not known (the
        # rest was never drawn); store the decisive BOUND on it:
        # confirmed -> p <= bound, unconfirmed -> p >= bound.
        assert bound is not None  # set together with outcome
        p_value = bound
        return {"confirmed": outcome, "p_value": round(p_value, 6),
                "theta0": round(theta0, 4), "conforming": conforming,
                "n": n, "planned": m, "attempted": attempted,
                "errors": errors, "early_decided": True,
                "calls": attempted}
    if n < MIN_CONFIRM_SAMPLES:
        return {"confirmed": None, "p_value": None,
                "theta0": round(theta0, 4), "conforming": conforming,
                "n": n, "planned": m, "attempted": attempted,
                "errors": errors, "early_decided": False,
                "calls": attempted}
    p_value, confirmed = confirmation_decision(conforming, n, theta0, alpha)
    return {"confirmed": confirmed, "p_value": round(p_value, 6),
            "theta0": round(theta0, 4), "conforming": conforming,
            "n": n, "planned": m, "attempted": attempted,
            "errors": errors, "early_decided": False, "calls": attempted}


def is_suspect(comp: dict) -> bool:
    """Scope 'suspect': besides CHANGED, also re-test probes that
    passed with dissenting samples and probes with no consensus —
    partial drift hides exactly there (a model that now answers the
    old way only half the time often shows 2-of-3 old answers)."""
    if comp["verdict"] == "UNSTABLE":
        return True
    return comp["verdict"] == "UNCHANGED" and "dissented" in comp["detail"]


def apply_confirmation(comparison: dict, result: dict, alpha: float) -> dict:
    """Fold a confirmation result into the probe's comparison dict."""
    if comparison["verdict"] != "CHANGED":
        # A suspect probe (UNCHANGED-with-dissent / UNSTABLE): a
        # confirmed drift promotes it to CHANGED; anything else
        # leaves its first-pass verdict untouched.
        comparison["confirmation"] = result
        if result["confirmed"] is True:
            comparison["detail"] += (
                f"; PROMOTED to CHANGED by confirmation: "
                f"{result['conforming']} of {result['n']} fresh "
                f"sample(s) match the baseline (null rate "
                f"{result['theta0']}, alpha {alpha})")
            comparison["verdict"] = "CHANGED"
            comparison["similarity"] = comparison.get("similarity")
        return comparison
    comparison["confirmation"] = result
    tail = (f"{result['conforming']} of {result['n']} fresh sample(s) "
            f"still match the baseline (null rate {result['theta0']}, "
            f"alpha {alpha})")
    rel = ""
    if result.get("early_decided"):
        rel = "<=" if result["confirmed"] else ">="
    if result["confirmed"] is True:
        comparison["detail"] += (
            f"; CONFIRMED: {tail}, p{rel or '='}{result['p_value']}")
    elif result["confirmed"] is False:
        comparison["verdict"] = "UNCONFIRMED"
        comparison["detail"] = (
            "first pass looked changed but did not replicate — "
            f"{tail}, p{rel or '='}{result['p_value']}; likely model noise "
            "(excluded from index). Original: " + comparison["detail"]
        )
    else:
        comparison["detail"] += (
            f"; confirmation INCONCLUSIVE ({result['n']} usable fresh "
            f"sample(s), {result['errors']} errored) — kept as CHANGED"
        )
    return comparison


def confirm_all(client, model: str, probes: list[dict],
                comparisons: list[dict], baseline_results: list[dict],
                m: int, alpha: float, scope: str = "changed",
                max_calls: int | None = None):
    """Confirm CHANGED comparisons (scope 'changed') or also the
    suspect ones (scope 'suspect') in place.

    Returns (calls_made, {probe_id: result}). The results dict is
    what `check` stores in the run file so `report` can replay the
    exact same verdicts without calling the endpoint. max_calls is
    a hard budget: once spent, remaining probes are inconclusive
    (a CHANGED stays CHANGED — never silently downgraded)."""
    by_id = {p["id"]: p for p in probes}
    base_by_id = {r["probe_id"]: r for r in baseline_results}
    calls = 0
    results: dict = {}
    for comp in comparisons:
        if comp["verdict"] != "CHANGED" and not (
                scope == "suspect" and is_suspect(comp)):
            continue
        probe = by_id.get(comp["probe_id"])
        base = base_by_id.get(comp["probe_id"])
        if probe is None or base is None:
            continue
        budget = None if max_calls is None else max(0, max_calls - calls)
        result = confirm_probe(client, model, probe, base, m, alpha, budget)
        calls += result["calls"]
        results[comp["probe_id"]] = result
        apply_confirmation(comp, result, alpha)
    return calls, results
