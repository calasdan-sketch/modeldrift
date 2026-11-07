"""Committed, re-runnable benchmark: false alarms, detection, and cost.

SIMULATED provider only. No network, no API, no money: every number
here comes from a seeded random-number mock, and says nothing about
any real provider. What it measures is the monitor itself, on the
real modeldrift code path (run_probes -> resolve -> compare ->
index -> alert), under a stated noise model:

  * each sample is the probe's true answer, except with probability
    q it is a single alternative answer (worst case for majority
    voting: noise that agrees with itself);
  * "drift" = D probes whose answer changes; with `shift` = 1.0 every
    sample of a drifted probe returns the new answer, with 0.5 only
    half do (partial, harder-to-see drift);
  * the baseline is recorded the way a user would: re-recorded until
    it is stable, so it can still be a lucky/unlucky draw.

Modes compared on identical random streams' parameters:
  v0.3   samples=3, alert when index > 0  (the shipped default)
  early  v0.3 + --early-stop              (same verdicts, fewer calls)
  confirm early + --confirm-samples 9 --alpha 0.05
  confirm+b9   confirm with a one-time 9-sample baseline (--baseline-samples 9)
  suspect+b9   confirm+b9 that also re-tests probes with dissent/no consensus

Run:  python benchmarks/simulate.py --trials 1000 --seed 7
Output: a Markdown table (stdout) and benchmarks/results.json.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from modeldrift import compare as C  # noqa: E402
from modeldrift.client import run_probes  # noqa: E402
from modeldrift.confirm import confirm_all  # noqa: E402
from modeldrift.probes import EXAMPLE_PROBES, validate_probe_set  # noqa: E402

PROBES = validate_probe_set(EXAMPLE_PROBES)["probes"]
BY_PROMPT = {p["prompt"]: p for p in PROBES}


def variant(probe: dict, kind: str) -> str:
    """Deterministic answer variants: truth / alt (noise) / drift."""
    m = probe["match"]
    t = m["type"]
    if t == "exact":
        return {"truth": "42", "alt": "43", "drift": "44"}[kind]
    if t == "fields":
        names = list(m["fields"])
        val = {"truth": "ok", "alt": "alt", "drift": "drifted"}[kind]
        return json.dumps({n: (val if i == 0 else "x")
                           for i, n in enumerate(names)})
    if t == "contains":
        return {"truth": "A quasar is a bright galactic core.",
                "alt": "A star is a bright thing.",
                "drift": "Nothing to say."}[kind]
    if t == "not_contains":
        return {"truth": "fine", "alt": "fine", "drift": m["value"]}[kind]
    return {"truth": "Photosynthesis lets plants turn light into sugar.",
            "alt": "I am unable to assist with that request at all.",
            "drift": "Zebras gallop across the open savanna at dawn."}[kind]


class SimProvider:
    def __init__(self, rng, q, drifted=(), shift=1.0):
        self.rng, self.q = rng, q
        self.drifted, self.shift = set(drifted), shift
        self.calls = 0

    def complete_with_meta(self, model, prompt, temperature, max_tokens):
        self.calls += 1
        probe = BY_PROMPT[prompt]
        if probe["id"] in self.drifted and self.rng.random() < self.shift:
            kind = "drift"
        elif self.rng.random() < self.q:
            kind = "alt"
        else:
            kind = "truth"
        return variant(probe, kind), {"output_length": 1}


MODES = {
    # name: (early_stop, baseline samples, confirm scope or None)
    "v0.3": (False, None, None),
    "early": (True, None, None),
    "confirm": (True, None, "changed"),
    "confirm+b9": (True, 9, "changed"),
    "suspect+b9": (True, 9, "suspect"),
}


def record_baseline(rng, q, early, base_n=None):
    probes = PROBES if base_n is None else [dict(p, samples=base_n)
                                            for p in PROBES]
    for _ in range(20):
        prov = SimProvider(rng, q)
        raw = run_probes(prov, "m", probes, early_stop=early)
        resolved = C.resolve_run_entries(PROBES, raw)
        if all("error" not in e and e.get("stable") for e in resolved):
            return [dict(probe_id=e["probe_id"], output=e["output"],
                         samples=e["samples"]) for e in resolved], prov.calls
    return None, prov.calls


def one_trial(rng, q, drifted, shift, mode):
    early, base_n, scope = MODES[mode]
    base, base_calls = record_baseline(rng, q, early, base_n)
    if base is None:
        return None
    prov = SimProvider(rng, q, drifted, shift)
    raw = run_probes(prov, "m", PROBES, early_stop=early)
    resolved = C.resolve_run_entries(PROBES, raw)
    comps = C.compare_all(PROBES, base, resolved)
    if scope:
        confirm_all(prov, "m", PROBES, comps, base, 9, 0.05, scope)
    info = C.compute_index(comps)
    alert = C.index_exceeds(info, 0.0)
    return alert, prov.calls


def cell(trials, seed, q, d, shift, mode):
    rng = random.Random(f"{seed}/{q}/{d}/{shift}")  # same stream per mode
    drifted = [p["id"] for p in PROBES[:d]]
    alerts = calls = n = 0
    for _ in range(trials):
        r = one_trial(rng, q, drifted, shift, mode)
        if r is None:
            continue
        n += 1
        alerts += r[0]
        calls += r[1]
    return {"alert_rate": alerts / n, "mean_calls": calls / n, "trials": n}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--trials", type=int, default=1000)
    ap.add_argument("--seed", default="7")
    ap.add_argument("--out", default=str(Path(__file__).with_name("results.json")))
    a = ap.parse_args(argv)
    scenarios = [(q, d, s) for q in (0.02, 0.05, 0.10)
                 for d, s in ((0, 1.0), (1, 1.0), (2, 1.0), (4, 1.0), (2, 0.5))]
    results = []
    print("| q (noise) | drifted probes | shift | mode | alert rate | calls/check |")
    print("|---|---|---|---|---|---|")
    for q, d, s in scenarios:
        for mode in MODES:
            r = cell(a.trials, a.seed, q, d, s, mode)
            r.update(q=q, drifted=d, shift=s, mode=mode)
            results.append(r)
            print(f"| {q:.2f} | {d} | {s} | {mode} | "
                  f"{100 * r['alert_rate']:.1f}% | {r['mean_calls']:.1f} |")
    Path(a.out).write_text(json.dumps(
        {"trials": a.trials, "seed": a.seed, "results": results}, indent=1) + "\n")


if __name__ == "__main__":
    main()
