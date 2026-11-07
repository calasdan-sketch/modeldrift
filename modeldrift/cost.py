"""Cost visibility: what a run will cost, and what it did cost.

modeldrift ships NO price table. Provider prices change and an
invented number is worse than none: you pass your own per-million-
token prices (--price-in / --price-out) and the arithmetic is
yours to check. Without prices you still get the exact request
counts, which is what the bill scales with.

Token estimates are a rough heuristic (characters / 4) — real
tokenizers differ, sometimes by a lot for code or non-English
text. The output side is an UPPER bound (every call hits its
max_tokens). Treat the dollar figure as a ceiling, not a quote.
"""

from __future__ import annotations

import math


def estimate_tokens(text: str) -> int:
    return max(1, math.ceil(len(text) / 4))


def plan(probes: list[dict], *, early_stop: bool = False,
         confirm_samples: int = 0, baseline_samples: int | None = None,
         ) -> dict:
    """Request counts and token bounds for baseline and check.

    check_min/check_max: first-stage calls with / without early
    stopping luck (min assumes every probe's majority lands as
    early as it can). confirm_max: extra calls if EVERY probe
    were CHANGED and no confirmation stopped early (a hard cap).
    """
    first = sum(p["samples"] for p in probes)
    first_min = sum(p["samples"] // 2 + 1 for p in probes) \
        if early_stop else first
    base_n = baseline_samples
    baseline_calls = (len(probes) * base_n) if base_n else first
    baseline_min = (len(probes) * (base_n // 2 + 1) if early_stop
                    else baseline_calls) if base_n else first_min
    in_tok = sum(estimate_tokens(p["prompt"]) * p["samples"] for p in probes)
    out_tok = sum(p["max_tokens"] * p["samples"] for p in probes)
    conf_max = len(probes) * confirm_samples
    conf_in = sum(estimate_tokens(p["prompt"]) * confirm_samples
                  for p in probes)
    conf_out = sum(p["max_tokens"] * confirm_samples for p in probes)
    b_in = (sum(estimate_tokens(p["prompt"]) for p in probes) * base_n
            if base_n else in_tok)
    b_out = (sum(p["max_tokens"] for p in probes) * base_n
             if base_n else out_tok)
    return {
        "probes": len(probes),
        "baseline_calls": baseline_calls,
        "baseline_calls_min": baseline_min,
        "check_calls": first,
        "check_calls_min": first_min,
        "confirm_calls_max": conf_max,
        "check_calls_max": first + conf_max,
        "baseline_tokens_in_est": b_in,
        "baseline_tokens_out_max": b_out,
        "check_tokens_in_est": in_tok + conf_in,
        "check_tokens_out_max": out_tok + conf_out,
    }


def dollars(tokens_in: float, tokens_out: float,
            price_in: float | None, price_out: float | None):
    """USD from per-million-token prices; None unless both given."""
    if price_in is None or price_out is None:
        return None
    return (tokens_in * price_in + tokens_out * price_out) / 1_000_000


def render_plan(p: dict, price_in=None, price_out=None) -> str:
    lines = [
        "modeldrift cost plan (no request is made by this command)",
        f"  probes: {p['probes']}",
        f"  baseline: {p['baseline_calls']} calls"
        + (f" (as few as {p['baseline_calls_min']} with --early-stop)"
           if p["baseline_calls_min"] < p["baseline_calls"] else ""),
        f"  each check: {p['check_calls']} calls"
        + (f" (as few as {p['check_calls_min']} with --early-stop)"
           if p["check_calls_min"] < p["check_calls"] else ""),
    ]
    if p["confirm_calls_max"]:
        lines.append(
            f"  + confirmation: only on probes that look changed, at "
            f"most {p['confirm_calls_max']} more calls "
            f"(hard cap {p['check_calls_max']} per check)")
    lines.append(
        f"  tokens per check (rough): ~{p['check_tokens_in_est']} in "
        f"(chars/4 heuristic), <= {p['check_tokens_out_max']} out "
        "(every call hitting max_tokens)")
    cost = dollars(p["check_tokens_in_est"], p["check_tokens_out_max"],
                   price_in, price_out)
    if cost is not None:
        lines.append(f"  ceiling per check at your prices: ~${cost:.4f}")
        lines.append(
            f"  ceiling per month (weekly check, 4.3 checks): "
            f"~${cost * 4.3:.4f}")
    else:
        lines.append(
            "  add --price-in / --price-out (USD per 1M tokens, from "
            "your provider's price page) for a dollar ceiling; "
            "modeldrift ships no price table")
    lines.append("  REAL RUNS COST REAL MONEY on a paid endpoint; local "
                 "endpoints (Ollama etc.) are free.")
    return "\n".join(lines) + "\n"


def render_usage(client, price_in=None, price_out=None) -> str:
    t = client.tokens
    parts = [f"usage: {client.request_count} request(s) sent "
             "(retries included)"]
    if t["reported"]:
        parts.append(f"endpoint-reported tokens: {t['prompt']} prompt + "
                     f"{t['completion']} completion")
        c = dollars(t["prompt"], t["completion"], price_in, price_out)
        if c is not None:
            parts.append(f"cost at your prices: ~${c:.4f}")
    else:
        parts.append("endpoint reported no token usage")
    return "; ".join(parts)
