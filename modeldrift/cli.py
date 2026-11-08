"""modeldrift CLI — provider-side model drift monitor.

Commands:
  init      write an example probe set (modeldrift-probes.json)
  probe     run a probe set once and print outputs (inspection)
  baseline  record baseline outputs for a model + endpoint
  check     re-run, compare, report drift; the gate/alert
  report    re-render the last check from stored files (no endpoint call)
  index     show the local weekly index (one number per model per week)
  estimate  print request/token counts and a cost ceiling (makes no request)
  history   audit trail: one hash-chained line per check (--verify)
  status    baseline age, last check, history chain state (no request)

Exit codes: 0 ok / no drift alert, 1 drift alert (check only),
2 usage error, endpoint error, or no verdict possible.

The gate's rule, stated plainly: a clean check means everything
was verified. A changed probe set, changed model, or changed
endpoint is an ERROR (re-baseline), never a drift verdict.
Endpoint failures are errors, never drift. A drift index is only
computed over probes that actually produced comparable outputs;
errored probes are listed loudly and excluded from the denominator.
If NO probe produced a comparable pair, the index is undefined and
the check exits 2 — never 0, because 0 would claim "no drift"
when nothing was measured. Likewise, if fewer than half the
probes produced comparable pairs, the check exits 2 ("no verdict:
low coverage") and writes no index entry — a verdict from a
minority of probes is not a verdict.

promptregress tests YOUR prompts; modeldrift monitors THEIR models.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import __author__, __version__
from . import baseline as basemod
from . import compare as comparemod
from . import confirm as confirmmod
from . import cost as costmod
from . import formats as fmtmod
from . import history as histmod
from . import report as reportmod
from .client import (
    EndpointError,
    OpenAIClient,
    resolve_api_key,
    run_probes,
    sanitize_endpoint,
)
from .compare import _strip_json_fence, index_exceeds, normalize
from .probes import EXAMPLE_PROBES, ProbeError, load_probe_set
from .textsafe import safe_text

DEFAULT_PROBES = "./modeldrift-probes.json"
DEFAULT_BASELINE = "./modeldrift-baseline.json"
DEFAULT_RUN = "./modeldrift-last-run.json"
DEFAULT_INDEX = "./modeldrift-index.json"
DEFAULT_HISTORY = "./modeldrift-history.jsonl"
DEFAULT_ENDPOINT = "http://127.0.0.1:11434/v1"
DEFAULT_API_KEY_ENV = "OPENAI_API_KEY"
DEFAULT_TIMEOUT = 120
DEFAULT_DRIFT_THRESHOLD = 0.0


def _fail(message: str) -> int:
    print(f"modeldrift: error: {safe_text(message)}", file=sys.stderr)
    return 2


def _load_probes(path: str):
    """Return (probe_set, None) on success, (None, message) on failure."""
    try:
        return load_probe_set(path), None
    except ProbeError as e:
        return None, str(e)


def _build_client(args) -> OpenAIClient | None:
    try:
        key = resolve_api_key(
            args.endpoint, args.api_key_env,
            allow_insecure=getattr(args, "allow_insecure_http", False))
    except EndpointError as e:
        print(f"modeldrift: error: {safe_text(e)}", file=sys.stderr)
        return None
    client = OpenAIClient(args.endpoint, key, timeout=args.timeout,
                          retries=getattr(args, "retries", 2))
    client.set_deadline(getattr(args, "deadline", None))
    return client


def _run_or_fail(client: OpenAIClient, model: str, probes: list[dict],
                 early_stop: bool = False):
    """Run probes; return (raw_results, full_failures).

    Raw results carry samples + per-attempt errors. A probe counts
    as a full failure only when ZERO samples succeeded — partial
    failures still yield a consensus (noted loudly, not hidden).
    Full failures are errors, never drift.
    """
    results = run_probes(client, model, probes, early_stop=early_stop)
    failures = []
    for r in results:
        if not r.get("samples"):
            detail = (r.get("errors") or ["probe produced no samples"])[0]
            failures.append((r["probe_id"], detail))
    return results, failures


def _validate_threshold(args) -> int | None:
    """Drift threshold is an INDEX threshold (0-100), not a probe
    similarity threshold (0-1) — the two knobs must not be confused.
    Returns an exit code on failure, None when valid."""
    threshold = args.drift_threshold
    if not 0 <= threshold <= 100:
        return _fail("--drift-threshold must be between 0 and 100 "
                     "(it is an index threshold, not a similarity "
                     "threshold)")
    return None


def _warn_single_sample_probes(probes: list[dict]) -> None:
    """Stderr warning for every samples=1 probe.

    One sample has no noise defence: a single differing sample
    cannot distinguish drift from provider noise. Warn, don't
    refuse — quick custom probes are legitimate, but the user
    should know what they gave up.
    """
    for probe in probes:
        if probe.get("samples", 1) == 1:
            print(
                f"modeldrift: warning: probe {probe['id']!r} uses "
                "samples=1 (no noise defence — a single sample "
                "cannot distinguish drift from provider noise)",
                file=sys.stderr,
            )


def _warn_fingerprint_changes(baseline: dict, resolved: list[dict]) -> None:
    """Stderr WARNING (not error, not drift) when the endpoint's
    system fingerprint changed since the baseline.

    A fingerprint rotation with stable outputs is still worth
    knowing — the provider may have swapped the backing model —
    but it is not itself a drift verdict, and it must never flip
    one. Probes/endpoints without a fingerprint on either side
    are skipped silently (many servers send none).
    """
    base_by_id = {
        r["probe_id"]: r for r in baseline.get("results", [])
    }
    for entry in resolved:
        base = base_by_id.get(entry["probe_id"])
        if not base:
            continue
        old = base.get("system_fingerprint")
        new = entry.get("system_fingerprint")
        if old and new and old != new:
            print(
                f"modeldrift: warning: system fingerprint changed "
                f"since baseline for probe {entry['probe_id']!r} "
                f"({old} -> {new}) — provider may have rotated the "
                "backing model; verdict unchanged",
                file=sys.stderr,
            )


def _warn_partial_errors(results: list[dict]) -> None:
    """Stderr warnings for probes with some failed attempts but a
    usable consensus. Partial failures are noted, never hidden."""
    for r in results:
        errors = r.get("errors") or []
        if errors and r.get("samples"):
            print(
                f"modeldrift: warning: probe {r['probe_id']}: "
                f"{len(errors)} of {len(errors) + len(r['samples'])} "
                f"attempt(s) errored: {errors[0]}",
                file=sys.stderr,
            )


def _validate_run_options(args) -> int | None:
    """Range-check the cost / confirmation knobs. Exit code or None."""
    cs = getattr(args, "confirm_samples", 0)
    if not 0 <= cs <= confirmmod.MAX_CONFIRM_SAMPLES:
        return _fail("--confirm-samples must be between 0 and "
                     f"{confirmmod.MAX_CONFIRM_SAMPLES}")
    if 0 < cs < confirmmod.MIN_CONFIRM_SAMPLES:
        return _fail("--confirm-samples must be 0 (off) or at least "
                     f"{confirmmod.MIN_CONFIRM_SAMPLES}: fewer cannot "
                     "support a test")
    alpha = getattr(args, "alpha", confirmmod.DEFAULT_ALPHA)
    if not 0 < alpha <= 0.5:
        return _fail("--alpha must be in (0, 0.5]")
    bs = getattr(args, "baseline_samples", None)
    if bs is not None and not 1 <= bs <= 30:
        return _fail("--baseline-samples must be between 1 and 30")
    mr = getattr(args, "max_requests", None)
    if mr is not None and mr < 1:
        return _fail("--max-requests must be at least 1")
    if getattr(args, "timeout", 1) < 1:
        return _fail("--timeout must be at least 1 second")
    dl = getattr(args, "deadline", None)
    if dl is not None and not (0 < dl < float("inf")):
        return _fail("--deadline must be a positive number of seconds")
    age = getattr(args, "max_baseline_age_days", None)
    if age is not None and not (0 < age < float("inf")):
        return _fail("--max-baseline-age-days must be a positive number")
    if getattr(args, "json", False) and \
            getattr(args, "format", "text") not in ("text", "json"):
        return _fail("--json and --format "
                     f"{args.format} conflict; use one")
    for name in ("price_in", "price_out"):
        v = getattr(args, name, None)
        if v is not None and (v != v or v < 0 or v == float("inf")):
            return _fail(f"--{name.replace('_', '-')} must be a "
                         "non-negative number (USD per 1M tokens)")
    if (getattr(args, "retries", 0) or 0) < 0 or \
            (getattr(args, "retries", 0) or 0) > 10:
        return _fail("--retries must be between 0 and 10")
    return None


def _budget_gate(args, planned: int) -> int | None:
    """Refuse BEFORE any call when the first-stage plan exceeds
    --max-requests (fail closed). Returns exit code or None."""
    mr = getattr(args, "max_requests", None)
    if mr is not None and planned > mr:
        return _fail(
            f"plan needs {planned} request(s) but --max-requests is "
            f"{mr}; nothing was sent (raise the cap, lower samples, "
            "or use --early-stop)")
    return None


def _signals(baseline: dict, resolved: list[dict], probes: list[dict]
             ) -> list[str]:
    """Informational drift signals that are NOT in the index and
    never flip a verdict: provider-reported model string changed,
    truncation, and a shift in output length. Printed to stderr and
    included in --json."""
    out: list[str] = []
    base_by_id = {r["probe_id"]: r for r in baseline.get("results", [])}
    ratios = []
    for entry in resolved:
        base = base_by_id.get(entry["probe_id"])
        if not base or "error" in entry:
            continue
        old, new = base.get("resolved_model"), entry.get("resolved_model")
        if old and new and old != new:
            out.append(
                f"provider-reported model string changed for probe "
                f"{entry['probe_id']!r}: {old!r} -> {new!r} (the alias "
                "may now point at a different snapshot)")
        if entry.get("finish_reason") == "length":
            out.append(
                f"probe {entry['probe_id']!r} was cut off by max_tokens "
                "(finish_reason=length): a truncated answer makes the "
                "comparison unreliable; raise max_tokens in the probe "
                "file and re-baseline")
        bl, cl = base.get("output_length"), entry.get("output_length")
        if bl and cl:
            ratios.append(cl / bl)
    if len(ratios) >= 3:
        ratios.sort()
        med = ratios[len(ratios) // 2]
        if med > 1.5 or med < 1 / 1.5:
            out.append(
                f"median answer length is {med:.2f}x the baseline's "
                "(verbosity shift; informational, not in the index)")
    return out


def cmd_estimate(args) -> int:
    loaded = _load_probes(args.probes)
    if loaded[0] is None:
        return _fail(loaded[1])
    bad = _validate_run_options(args)
    if bad is not None:
        return bad
    plan = costmod.plan(
        loaded[0]["probes"], early_stop=args.early_stop,
        confirm_samples=args.confirm_samples,
        baseline_samples=args.baseline_samples)
    resolution = _resolution(len(loaded[0]["probes"]))
    if args.json:
        cost = costmod.dollars(plan["check_tokens_in_est"],
                               plan["check_tokens_out_max"],
                               args.price_in, args.price_out)
        print(json.dumps({"plan": plan, "check_cost_ceiling_usd": cost,
                          "resolution": resolution}, indent=2))
    else:
        print(costmod.render_plan(plan, args.price_in, args.price_out),
              end="")
        print(resolution["note"])
    return 0


def _resolution(n: int) -> dict:
    """What a probe set of n probes can and cannot tell you. The index
    moves in steps of 100/n, and with few probes the 95% interval is
    wide: this is the honest 'power' note (free; sends nothing)."""
    none = comparemod.wilson_interval(0, n)
    one = comparemod.wilson_interval(1, n)
    out: dict[str, Any] = {"probes": n, "step": round(100.0 / n, 2),
           "ci95_if_0_changed": [0.0, round(100 * none[1], 1)],
           "ci95_if_1_changed": [round(100 * one[0], 1),
                                 round(100 * one[1], 1)]}
    out["note"] = (
        f"resolution: {n} probe(s) -> the drift index moves in steps of "
        f"{out['step']:.2f}. If nothing changed, the true drift could "
        f"still be up to {out['ci95_if_0_changed'][1]}% (95% interval); "
        f"if 1 probe changed, the true rate is between "
        f"{out['ci95_if_1_changed'][0]}% and {out['ci95_if_1_changed'][1]}%. "
        "More probes narrow this; more samples per probe make each verdict "
        "steadier but do not narrow this interval.")
    return out


def cmd_init(args) -> int:
    path = Path(args.probes)
    if path.exists() and not args.force:
        return _fail(
            f"probe file already exists: {path} (re-run with --force)"
        )
    path.write_text(
        json.dumps(EXAMPLE_PROBES, indent=2) + "\n", encoding="utf-8"
    )
    print(f"wrote standard probe set: {path} ({len(EXAMPLE_PROBES['probes'])} probes)")  # type: ignore[arg-type]
    print("next: modeldrift baseline --model <model> --endpoint <url>")
    return 0


def cmd_probe(args) -> int:
    loaded = _load_probes(args.probes)
    if loaded[0] is None:
        return _fail(loaded[1])
    probe_set = loaded[0]
    bad = _validate_run_options(args)
    if bad is not None:
        return bad
    gate = _budget_gate(args, sum(p["samples"] for p in probe_set["probes"]))
    if gate is not None:
        return gate
    client = _build_client(args)
    if client is None:
        return 2
    results, failures = _run_or_fail(client, args.model, probe_set["probes"])
    resolved = comparemod.resolve_run_entries(probe_set["probes"], results)
    if args.json:
        print(json.dumps({
            "model": args.model,
            "endpoint": sanitize_endpoint(args.endpoint),
            "probe_set_hash": probe_set["hash"], "probes": resolved,
        }, indent=2))
    else:
        for entry in resolved:
            pid = safe_text(entry["probe_id"])
            if "error" in entry:
                print(f"--- {pid} ---\nERROR: {safe_text(entry['error'])}")
            elif entry.get("stable") is False:
                print(f"--- {pid} ---\n"
                      f"UNSTABLE: samples disagree — no consensus\n"
                      f"{safe_text(entry['output'])}")
            else:
                print(f"--- {pid} ---\n{safe_text(entry['output'])}")
    _warn_partial_errors(results)
    if failures:
        for pid, msg in failures:
            print(f"modeldrift: error: probe {safe_text(pid)}: "
                  f"{safe_text(msg)}", file=sys.stderr)
        return 2
    return 0


def cmd_baseline(args) -> int:
    loaded = _load_probes(args.probes)
    if loaded[0] is None:
        return _fail(loaded[1])
    probe_set = loaded[0]
    bad = _validate_run_options(args)
    if bad is not None:
        return bad
    _warn_single_sample_probes(probe_set["probes"])
    # A bigger BASELINE sample is the cheapest accuracy there is:
    # it is paid once, and every later check is judged against it.
    # The probe-set hash is untouched (it covers the check design).
    run_probe_list = probe_set["probes"]
    if args.baseline_samples:
        run_probe_list = [dict(p, samples=args.baseline_samples)
                          for p in run_probe_list]
    planned = sum(p["samples"] for p in run_probe_list)
    gate = _budget_gate(args, planned)
    if gate is not None:
        return gate
    client = _build_client(args)
    if client is None:
        return 2
    results, failures = _run_or_fail(client, args.model, run_probe_list,
                                     early_stop=args.early_stop)
    if failures:
        for pid, msg in failures:
            print(f"modeldrift: error: probe {safe_text(pid)}: "
                  f"{safe_text(msg)}", file=sys.stderr)
        return _fail("refusing to write a partial baseline (endpoint errors)")
    resolved = comparemod.resolve_run_entries(run_probe_list, results)
    unstable = [e["probe_id"] for e in resolved if e.get("stable") is False]
    if unstable:
        return _fail(
            "refusing to write an unstable baseline — these probes' "
            f"samples disagree: {', '.join(unstable)} (increase samples, "
            "or drop the probe; a baseline that cannot reproduce "
            "itself proves nothing)"
        )
    # Baseline validation symmetry: a baseline that already
    # violates its own match rule is a misconfigured probe, and
    # every future check would report CHANGED with no drift.
    # not_contains (existing): baseline must not contain the
    # forbidden substring. contains (new): baseline must contain
    # the expected substring. fields (new): baseline must be a
    # valid JSON object containing every required field. All
    # three refuse with a "misconfigured probe" message.
    by_id = {p["id"]: p for p in probe_set["probes"]}
    for entry in resolved:
        probe = by_id[entry["probe_id"]]
        mtype = probe["match"]["type"]
        if mtype == "not_contains":
            value = normalize(probe["match"]["value"]).casefold()
            if value in normalize(entry["output"]).casefold():
                return _fail(
                    f"probe {entry['probe_id']!r} is a misconfigured "
                    "probe: its baseline output already contains the "
                    f"forbidden substring {probe['match']['value']!r} — "
                    "fix the probe, don't baseline a violation"
                )
        elif mtype == "contains":
            value = normalize(probe["match"]["value"]).casefold()
            if value not in normalize(entry["output"]).casefold():
                return _fail(
                    f"probe {entry['probe_id']!r} is a misconfigured "
                    "probe: its baseline output lacks the expected "
                    f"substring {probe['match']['value']!r} — fix the "
                    "probe, don't baseline a guaranteed CHANGED"
                )
        elif mtype == "fields":
            try:
                doc = comparemod.loads_json(_strip_json_fence(entry["output"]))
            except json.JSONDecodeError:
                return _fail(
                    f"probe {entry['probe_id']!r} is a misconfigured "
                    "probe: its baseline output is not valid JSON — "
                    "fix the probe, don't baseline a guaranteed CHANGED"
                )
            if not isinstance(doc, dict):
                return _fail(
                    f"probe {entry['probe_id']!r} is a misconfigured "
                    "probe: its baseline output is not a JSON object — "
                    "fix the probe"
                )
            missing = [f for f in probe["match"]["fields"]
                       if f not in doc]
            if missing:
                return _fail(
                    f"probe {entry['probe_id']!r} is a misconfigured "
                    "probe: its baseline output is missing required "
                    f"field(s) {', '.join(missing)} — fix the probe, "
                    "don't baseline a guaranteed CHANGED"
                )
    _warn_partial_errors(results)
    display_endpoint = sanitize_endpoint(args.endpoint)
    baseline = basemod.build_baseline(
        args.model, display_endpoint, probe_set["hash"],
        probe_set["version"], resolved,
    )
    try:
        basemod.write_baseline(args.baseline, baseline, force=args.force)
    except basemod.BaselineError as e:
        return _fail(str(e))
    for entry in resolved:
        if entry.get("finish_reason") == "length":
            print(f"modeldrift: warning: probe {safe_text(entry['probe_id'])!r} "
                  "was cut off by max_tokens (finish_reason=length) — "
                  "its baseline is a truncated answer", file=sys.stderr)
    _record_baseline_history(args, display_endpoint, probe_set["hash"],
                             len(resolved), client.request_count)
    usage = costmod.render_usage(client, args.price_in, args.price_out)
    if args.json:
        print(json.dumps({
            "baseline": args.baseline, "model": args.model,
            "endpoint": display_endpoint.rstrip("/"),
            "probe_set_hash": probe_set["hash"],
            "probes": len(resolved),
            "requests": client.request_count,
        }, indent=2))
    else:
        print(
            f"baseline written: {args.baseline} "
            f"({len(resolved)} probes, model {safe_text(args.model)}, "
            f"probe set {probe_set['hash'][:12]})"
        )
        print(usage, file=sys.stderr)
    return 0


def _verdict_and_report(args, probe_set, baseline, comparisons) -> tuple[int, dict, bool]:
    """Compute index + alert + rendered outputs. Returns (exit, info, alert).

    The alert test uses the full-precision index (see
    compare.compute_index); the displayed number is rounded only.
    """
    index_info = comparemod.compute_index(comparisons)
    if index_info["index"] is None:
        return 2, index_info, False
    alert = index_exceeds(index_info, args.drift_threshold)
    return (1 if alert else 0), index_info, alert


def _render_report(args, model, endpoint, index_info, comparisons,
                   threshold, probe_hash, alert, extras=None) -> str:
    """One place that turns a verdict into the chosen output format."""
    fmt = "json" if getattr(args, "json", False) else \
        getattr(args, "format", "text")
    if fmt == "json":
        return json.dumps(reportmod.render_json(
            model, endpoint, index_info, comparisons, threshold,
            probe_hash, alert, extras), indent=2) + "\n"
    if fmt == "markdown":
        return fmtmod.render_markdown(model, endpoint, index_info,
                                      comparisons, threshold, probe_hash)
    if fmt == "junit":
        return fmtmod.render_junit(model, endpoint, index_info,
                                   comparisons, threshold, probe_hash)
    if fmt == "prometheus":
        return fmtmod.render_prometheus(model, endpoint, index_info,
                                        comparisons, threshold, probe_hash)
    return reportmod.render_text(model, endpoint, index_info, comparisons,
                                 threshold, probe_hash)


def _record_history(args, model, endpoint, probe_hash, index_info,
                    outcome, alert, requests) -> bool:
    """Append one audit line. Returns False (after saying why) on
    failure; never raises. --no-history skips it."""
    if getattr(args, "no_history", False):
        return True
    try:
        histmod.append(args.history_file, {
            "at": basemod._utcnow(), "tool_version": __version__,
            "model": model, "endpoint": endpoint,
            "probe_set_hash": probe_hash, "outcome": outcome,
            "alert": bool(alert), "threshold": args.drift_threshold,
            "index": index_info["index"], "changed": index_info["changed"],
            "unchanged": index_info["unchanged"],
            "errors": index_info["errors"],
            "unstable": index_info.get("unstable", 0),
            "unconfirmed": index_info.get("unconfirmed", 0),
            "total": index_info["total"], "requests": requests,
            "ci_low": index_info.get("ci_low"),
            "ci_high": index_info.get("ci_high"),
        })
    except (histmod.HistoryError, OSError, TimeoutError) as e:
        print(f"modeldrift: error: could not record check history: "
              f"{safe_text(e)}", file=sys.stderr)
        return False
    return True


def _record_baseline_history(args, endpoint, probe_hash, n_probes,
                             requests) -> None:
    """The audit trail must show when 'normal' was (re)defined.
    The baseline is already safely written, so a failure here warns
    instead of failing."""
    if getattr(args, "no_history", False):
        return
    try:
        histmod.append(args.history_file, {
            "at": basemod._utcnow(), "tool_version": __version__,
            "model": args.model, "endpoint": endpoint.rstrip("/"),
            "probe_set_hash": probe_hash, "outcome": "baseline",
            "forced": bool(args.force), "probes": n_probes,
            "requests": requests,
        })
    except (histmod.HistoryError, OSError, TimeoutError) as e:
        print("modeldrift: warning: baseline written but could not be "
              f"recorded in the history: {safe_text(e)}", file=sys.stderr)


def _warn_baseline_age(args, baseline: dict) -> None:
    limit = getattr(args, "max_baseline_age_days", None)
    if limit is None:
        return
    age = baseline_age_days(baseline)
    if age is None:
        print("modeldrift: warning: baseline has no readable created_at; "
              "cannot check its age", file=sys.stderr)
    elif age > limit:
        print(f"modeldrift: warning: baseline is {age:.0f} day(s) old "
              f"(limit {limit:g}); consider `baseline --force` if the "
              "model or your accepted behaviour has moved on",
              file=sys.stderr)


def baseline_age_days(baseline: dict, now=None):
    from datetime import datetime, timezone
    raw = baseline.get("created_at")
    try:
        t = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return ((now or datetime.now(timezone.utc)) - t).total_seconds() / 86400


def cmd_check(args) -> int:
    loaded = _load_probes(args.probes)
    if loaded[0] is None:
        return _fail(loaded[1])
    threshold_error = _validate_threshold(args)
    if threshold_error is not None:
        return threshold_error
    probe_set = loaded[0]
    bad = _validate_run_options(args)
    if bad is not None:
        return bad
    _warn_single_sample_probes(probe_set["probes"])
    display_endpoint = sanitize_endpoint(args.endpoint)
    try:
        baseline = basemod.read_baseline(args.baseline)
        basemod.check_identity(
            baseline, args.model, display_endpoint, probe_set["hash"]
        )
    except basemod.BaselineError as e:
        return _fail(str(e))
    _warn_baseline_age(args, baseline)
    first_stage = sum(p["samples"] for p in probe_set["probes"])
    gate = _budget_gate(args, first_stage)
    if gate is not None:
        return gate
    client = _build_client(args)
    if client is None:
        return 2
    results, _failures = _run_or_fail(client, args.model, probe_set["probes"],
                                      early_stop=args.early_stop)
    resolved = comparemod.resolve_run_entries(probe_set["probes"], results)
    comparisons = comparemod.compare_all(
        probe_set["probes"], baseline["results"], resolved
    )
    confirmation_doc = None
    if args.confirm_samples:
        budget = None
        if args.max_requests is not None:
            budget = max(0, args.max_requests - client.request_count)
        _calls, conf_results = confirmmod.confirm_all(
            client, args.model, probe_set["probes"], comparisons,
            baseline["results"], args.confirm_samples, args.alpha,
            args.confirm_scope, max_calls=budget)
        confirmation_doc = {
            "scope": args.confirm_scope, "alpha": args.alpha,
            "samples": args.confirm_samples, "results": conf_results,
        }
    exit_code, index_info, alert = _verdict_and_report(
        args, probe_set, baseline, comparisons
    )
    _warn_fingerprint_changes(baseline, resolved)
    signals = _signals(baseline, resolved, probe_set["probes"])
    for note in signals:
        print(f"modeldrift: warning: {safe_text(note)}", file=sys.stderr)
    usage_line = costmod.render_usage(client, args.price_in, args.price_out)
    extras = {
        "requests": client.request_count,
        "tokens_reported": dict(client.tokens),
        "signals": signals,
    }
    if confirmation_doc:
        extras["confirmation"] = confirmation_doc
    if not args.confirm_samples and any(
            c["verdict"] == "CHANGED" for c in comparisons):
        print("modeldrift: note: a CHANGED verdict rests on only "
              f"{min(p['samples'] for p in probe_set['probes'])}+ samples "
              "per probe; add --confirm-samples 9 to re-test changed "
              "probes with fresh samples and tell drift from noise "
              "(costs extra calls ONLY for probes that look changed)",
              file=sys.stderr)
    # COVERAGE FLOOR: a verdict computed from less than half the
    # probes is not a verdict — it is a guess with a number on
    # it. Below 50% comparable, exit 2 ("no verdict: low
    # coverage") and write NEITHER a run file NOR an index entry,
    # regardless of what the partial index value says. A 6/11
    # check still alerts normally; a 1/11 check does not pass
    # green on one surviving probe.
    low_coverage = (
        index_info["index"] is not None
        and index_info["total"] > 0
        and index_info["comparable"] / index_info["total"] < 0.5
    )
    if exit_code == 2 or low_coverage:
        _warn_partial_errors(results)
        print(_render_report(
            args, args.model, display_endpoint.rstrip("/"), index_info,
            comparisons, args.drift_threshold, probe_set["hash"], False,
            extras), end="")
        if not args.json:
            print(usage_line, file=sys.stderr)
        # An audit trail must show the gaps too: a check that could
        # not reach a verdict is recorded as such, never skipped.
        _record_history(args, args.model, display_endpoint.rstrip("/"),
                        probe_set["hash"], index_info, "no-verdict",
                        False, client.request_count)
        if low_coverage:
            print(
                "modeldrift: error: no verdict: low coverage "
                f"({index_info['comparable']} of {index_info['total']} "
                "probes comparable — below the 50% floor; no index "
                "entry written)",
                file=sys.stderr,
            )
        else:
            print(
                "modeldrift: error: no drift verdict possible "
                "(no comparable probes — see ERROR lines above)",
                file=sys.stderr,
            )
        return 2
    # Store the RAW run (samples) + weekly index entry BEFORE
    # printing, so `report` and `index` reproduce exactly what was
    # just judged. The run file stores raw samples; `report`
    # resolves them the same way `check` did. A corrupt index
    # file fails loud here and is left untouched (the run file
    # was already written; the verdict is printed nowhere — fix
    # the index file and re-run).
    run = basemod.build_run(
        args.model, display_endpoint, probe_set["hash"], results,
        confirmation=confirmation_doc,
    )
    basemod.write_run(args.run_file, run)
    try:
        reportmod.update_index(
            args.index_file, args.model, index_info,
            probe_set_hash=probe_set["hash"], endpoint=display_endpoint,
        )
    except reportmod.CorruptIndexError as e:
        return _fail(str(e))
    history_ok = _record_history(
        args, args.model, display_endpoint.rstrip("/"), probe_set["hash"],
        index_info, "alert" if alert else "ok", alert,
        client.request_count)
    # A broken audit trail never swallows the verdict: the report is
    # still printed, and a clean result becomes exit 2 (the check
    # could not be recorded). A drift alert stays exit 1.
    if not history_ok and exit_code == 0:
        exit_code = 2
    _warn_partial_errors(results)
    print(_render_report(
        args, args.model, display_endpoint.rstrip("/"), index_info,
        comparisons, args.drift_threshold, probe_set["hash"], alert,
        extras), end="")
    if not args.json:
        print(usage_line, file=sys.stderr)
    return exit_code


def cmd_report(args) -> int:
    loaded = _load_probes(args.probes)
    if loaded[0] is None:
        return _fail(loaded[1])
    threshold_error = _validate_threshold(args)
    if threshold_error is not None:
        return threshold_error
    probe_set = loaded[0]
    try:
        baseline = basemod.read_baseline(args.baseline)
        run = basemod.read_run(args.run_file)
    except basemod.BaselineError as e:
        return _fail(str(e))
    if run["probe_set_hash"] != baseline["probe_set_hash"]:
        return _fail(
            "run file is from a different probe set than the baseline "
            "— re-run `modeldrift check`"
        )
    # Report identity check: the run's model + endpoint must match
    # the baseline, with the same messages as check_identity — a
    # swapped-model run file must not silently re-render as if it
    # belonged to this baseline.
    try:
        basemod.check_identity(
            baseline, run["model"],
            sanitize_endpoint(run["endpoint"]),
            run["probe_set_hash"],
        )
    except basemod.BaselineError as e:
        return _fail(str(e))
    if probe_set["hash"] != baseline["probe_set_hash"]:
        return _fail(
            "current probe file differs from the baseline probe set "
            "— re-run `modeldrift check` with the matching probe file"
        )
    # Resolve the stored raw samples exactly as `check` did, so the
    # re-rendered verdict matches the original one.
    resolved = comparemod.resolve_run_entries(
        probe_set["probes"], run["results"]
    )
    comparisons = comparemod.compare_all(
        probe_set["probes"], baseline["results"], resolved
    )
    stored = run.get("confirmation")
    if isinstance(stored, dict) and isinstance(stored.get("results"), dict):
        alpha = stored.get("alpha", confirmmod.DEFAULT_ALPHA)
        for comp in comparisons:
            res = stored["results"].get(comp["probe_id"])
            if isinstance(res, dict):
                confirmmod.apply_confirmation(comp, res, alpha)
    index_info = comparemod.compute_index(comparisons)
    alert = (
        index_info["index"] is not None
        and index_exceeds(index_info, args.drift_threshold)
    )
    # Legacy baselines may store a raw (userinfo-bearing) endpoint;
    # sanitize defensively at render time.
    display_endpoint = sanitize_endpoint(baseline["endpoint"])
    print(_render_report(
        args, baseline["model"], display_endpoint, index_info,
        comparisons, args.drift_threshold, baseline["probe_set_hash"],
        alert), end="")
    return 0  # report never fails the run — it re-renders a verdict


def cmd_index(args) -> int:
    try:
        doc = reportmod.read_index(args.index_file)
    except reportmod.CorruptIndexError as e:
        return _fail(str(e))
    if args.json and args.csv:
        return _fail("--json and --csv conflict; use one")
    if args.json:
        print(json.dumps(doc, indent=2))
    elif args.csv:
        print(reportmod.render_index_csv(doc), end="")
    else:
        print(reportmod.render_index_text(doc), end="")
    return 0


def cmd_history(args) -> int:
    status = histmod.verify(args.history_file)
    try:
        records = histmod.read(args.history_file)
    except histmod.HistoryError as e:
        return _fail(str(e))
    if args.limit < 1:
        return _fail("--limit must be at least 1")
    shown = records[-args.limit:]
    if args.json:
        print(json.dumps({"verify": status, "records": shown}, indent=2))
    else:
        if not records:
            print("no checks recorded yet")
        for r in shown:
            idx = r.get("index")
            if r.get("outcome") == "baseline":
                print(safe_text(
                    f"#{r.get('seq')} {r.get('at')} {r.get('model')} "
                    f"baseline recorded ({r.get('probes')} probes"
                    f"{', forced' if r.get('forced') else ''}) "
                    f"hash {str(r.get('hash'))[:12]}"))
                continue
            print(safe_text(
                f"#{r.get('seq')} {r.get('at')} {r.get('model')} "
                f"{r.get('outcome')} index="
                f"{'n/a' if idx is None else format(idx, '.2f')} "
                f"({r.get('changed')} changed, {r.get('errors')} errored, "
                f"{r.get('requests')} requests) hash {str(r.get('hash'))[:12]}"
            ))
        if args.verify or not status["ok"]:
            print("chain: " + ("OK" if status["ok"] else "BROKEN")
                  + f" ({status['count']} record(s))"
                  + (f"; newest hash {status['last_hash']}"
                     if status["last_hash"] else ""))
            for prob in status["problems"]:
                print("  " + safe_text(prob))
    if args.verify and not status["ok"]:
        return 2
    return 0


def cmd_status(args) -> int:
    for flag in ("max_baseline_age_days", "max_check_age_days"):
        v = getattr(args, flag)
        if v is not None and not 0 < v < float("inf"):
            return _fail(f"--{flag.replace('_', '-')} must be a "
                         "positive number")
    try:
        baseline = basemod.read_baseline(args.baseline)
    except basemod.BaselineError as e:
        return _fail(str(e))
    age = baseline_age_days(baseline)
    out = {
        "model": baseline["model"], "endpoint": baseline["endpoint"],
        "probe_set_hash": baseline["probe_set_hash"],
        "baseline_created_at": baseline.get("created_at"),
        "baseline_age_days": None if age is None else round(age, 1),
        "baseline_probes": len(baseline["results"]),
        "last_run_at": None, "last_check": None, "history": None,
        "warnings": [],
    }
    try:
        out["last_run_at"] = basemod.read_run(args.run_file).get(
            "recorded_at")
    except basemod.BaselineError:
        pass
    records: list = []
    try:
        records = histmod.read(args.history_file)
        chain = histmod.verify(args.history_file)
        out["history"] = {"records": len(records), "chain_ok": chain["ok"]}
        done = [r for r in records if r.get("outcome") != "baseline"]
        if done:
            last = done[-1]
            out["last_check"] = {k: last.get(k) for k in
                                 ("at", "outcome", "index", "alert")}
        if not chain["ok"]:
            out["warnings"].append("history chain is BROKEN; run "
                                   "`modeldrift history --verify`")
    except histmod.HistoryError as e:
        out["warnings"].append(str(e))
    lim = args.max_baseline_age_days
    if lim is not None and age is None:
        out["warnings"].append("baseline has no readable created_at; "
                               "cannot check its age")
    elif lim is not None and age > lim:
        out["warnings"].append(f"baseline is {age:.0f} day(s) old "
                               f"(limit {lim:g})")
    stale = False
    if args.max_check_age_days is not None:
        # Dead-man's switch: the monitor itself must be watched. If
        # the scheduled job stops running, nothing alerts - so ask.
        checks = [r for r in records if r.get("outcome") in ("ok", "alert")]
        last_at = checks[-1].get("at") if checks else out["last_run_at"]
        since = baseline_age_days({"created_at": last_at})
        out["last_check_age_days"] = None if since is None else round(since, 2)
        if since is None or since > args.max_check_age_days:
            stale = True
            out["warnings"].append(
                "no recent completed check "
                + ("(none recorded)" if since is None else
                   f"(last was {since:.1f} day(s) ago, limit "
                   f"{args.max_check_age_days:g})")
                + "; is the scheduled job still running?")
    out["stale"] = stale
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        for k in ("model", "endpoint", "probe_set_hash",
                  "baseline_created_at", "baseline_age_days",
                  "baseline_probes", "last_run_at", "last_check",
                  "history"):
            print(safe_text(f"{k}: {out[k]}"))
        for w in out["warnings"]:
            print(safe_text(f"warning: {w}"))
    return 1 if stale else 0


def _price_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--price-in", type=float, default=None, metavar="USD_PER_1M",
        help="your input price, USD per 1M tokens (modeldrift ships no "
        "price table); with --price-out enables dollar figures")
    parser.add_argument(
        "--price-out", type=float, default=None, metavar="USD_PER_1M",
        help="your output price, USD per 1M tokens")


def _common_endpoint(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--probes", default=DEFAULT_PROBES)
    parser.add_argument("--endpoint", default=DEFAULT_ENDPOINT)
    parser.add_argument("--model", required=True)
    parser.add_argument("--api-key-env", default=DEFAULT_API_KEY_ENV)
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--deadline", type=float, default=None, metavar="SECONDS",
        help="wall-clock cap for the whole command: once reached, no "
        "further request is sent and unfinished probes are ERRORs "
        "(so a hung provider cannot hang your cron job)")
    parser.add_argument(
        "--retries", type=int, default=2,
        help="retries for HTTP 429/502/503/504 only (honours "
        "Retry-After, max 30 s each); 0 disables. Default 2")
    parser.add_argument(
        "--allow-insecure-http", action="store_true",
        help="allow sending the API key over cleartext http:// to a "
        "non-loopback host (refused by default)")
    parser.add_argument(
        "--max-requests", type=int, default=None, metavar="N",
        help="hard cap on requests this command may send; refuses "
        "BEFORE sending if the plan exceeds it")
    parser.add_argument(
        "--early-stop", action="store_true",
        help="stop sampling a probe once a majority of its samples "
        "agree: identical verdicts, fewer billed calls")
    _price_args(parser)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="modeldrift",
        description="Provider-side model drift monitor: fixed probe set, "
        "fixed evals, drift alerts with diffs.",
    )
    parser.add_argument(
        "--version", action="version",
        version=f"modeldrift {__version__} "
        f"(c) 2026 {__author__}, MIT License")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="write an example probe set")
    p_init.add_argument("--probes", default=DEFAULT_PROBES)
    p_init.add_argument("--force", action="store_true")
    p_init.set_defaults(func=cmd_init)

    p_probe = sub.add_parser("probe", help="run a probe set once")
    _common_endpoint(p_probe)
    p_probe.set_defaults(func=cmd_probe)

    p_base = sub.add_parser("baseline", help="record baseline outputs")
    _common_endpoint(p_base)
    p_base.add_argument("--baseline", default=DEFAULT_BASELINE)
    p_base.add_argument("--force", action="store_true")
    p_base.add_argument(
        "--baseline-samples", type=int, default=None, metavar="N",
        help="draw N samples per probe for the baseline only (1-30). "
        "A one-time cost that makes every later check more reliable; "
        "does not change the probe-set hash")
    p_base.add_argument("--history-file", default=DEFAULT_HISTORY)
    p_base.add_argument(
        "--no-history", action="store_true",
        help="do not record this baseline in the audit trail")
    p_base.set_defaults(func=cmd_baseline)

    p_check = sub.add_parser("check", help="re-run, compare, report drift")
    _common_endpoint(p_check)
    p_check.add_argument("--baseline", default=DEFAULT_BASELINE)
    p_check.add_argument("--run-file", default=DEFAULT_RUN)
    p_check.add_argument("--index-file", default=DEFAULT_INDEX)
    p_check.add_argument("--drift-threshold", type=float,
                         default=DEFAULT_DRIFT_THRESHOLD,
                         help="alert when the drift INDEX (0-100) exceeds "
                         "this; probe sensitivity lives in the probe "
                         "file's similarity thresholds, not here")
    p_check.add_argument(
        "--confirm-samples", type=int, default=0, metavar="M",
        help="re-test probes that look changed with M FRESH samples "
        "(0 = off; 9 recommended) and alert only if the change "
        "replicates; costs extra calls only for changed probes")
    p_check.add_argument(
        "--alpha", type=float, default=confirmmod.DEFAULT_ALPHA,
        help="significance level of the confirmation test "
        "(default 0.05)")
    p_check.add_argument(
        "--confirm-scope", choices=confirmmod.SCOPES, default="changed",
        help="'changed' re-tests CHANGED probes (cheapest); 'suspect' "
        "also re-tests probes that passed with dissent or had no "
        "consensus (more power against partial drift, more calls)")
    p_check.add_argument(
        "--format", choices=("text", "json", "markdown", "junit", "prometheus"),
        default="text", help="report format (--json is the same as "
        "--format json). markdown suits a PR comment; junit suits CI "
        "test reporters; prometheus writes the text exposition format "
        "for a node_exporter textfile (nothing is sent anywhere)")
    p_check.add_argument("--history-file", default=DEFAULT_HISTORY)
    p_check.add_argument(
        "--no-history", action="store_true",
        help="do not append this check to the audit trail")
    p_check.add_argument(
        "--max-baseline-age-days", type=float, default=None, metavar="N",
        help="warn (stderr) when the baseline is older than N days")
    p_check.set_defaults(func=cmd_check)

    p_est = sub.add_parser(
        "estimate", help="print request/token counts and a cost "
        "ceiling; makes no request")
    p_est.add_argument("--probes", default=DEFAULT_PROBES)
    p_est.add_argument("--early-stop", action="store_true")
    p_est.add_argument("--confirm-samples", type=int, default=0)
    p_est.add_argument("--baseline-samples", type=int, default=None)
    p_est.add_argument("--json", action="store_true")
    _price_args(p_est)
    p_est.set_defaults(func=cmd_estimate)

    p_report = sub.add_parser(
        "report", help="re-render the last check (no endpoint call)"
    )
    p_report.add_argument("--probes", default=DEFAULT_PROBES)
    p_report.add_argument("--baseline", default=DEFAULT_BASELINE)
    p_report.add_argument("--run-file", default=DEFAULT_RUN)
    p_report.add_argument("--drift-threshold", type=float,
                          default=DEFAULT_DRIFT_THRESHOLD,
                          help="alert when the drift INDEX (0-100) exceeds "
                          "this; probe sensitivity lives in the probe "
                          "file's similarity thresholds, not here")
    p_report.add_argument("--json", action="store_true")
    p_report.add_argument(
        "--format", choices=("text", "json", "markdown", "junit", "prometheus"),
        default="text")
    p_report.set_defaults(func=cmd_report)

    p_index = sub.add_parser(
        "index", help="show the local weekly index"
    )
    p_index.add_argument("--index-file", default=DEFAULT_INDEX)
    p_index.add_argument("--json", action="store_true")
    p_index.add_argument("--csv", action="store_true",
                         help="one CSV row per entry (spreadsheet "
                         "formulas in text fields are neutralised)")
    p_index.set_defaults(func=cmd_index)

    p_hist = sub.add_parser(
        "history", help="audit trail of every check (hash-chained)")
    p_hist.add_argument("--history-file", default=DEFAULT_HISTORY)
    p_hist.add_argument("--verify", action="store_true",
                        help="walk the hash chain; exit 2 if broken")
    p_hist.add_argument("--limit", type=int, default=20,
                        help="show only the newest N records (default 20)")
    p_hist.add_argument("--json", action="store_true")
    p_hist.set_defaults(func=cmd_history)

    p_stat = sub.add_parser(
        "status", help="baseline age, last check and history state; "
        "makes no request")
    p_stat.add_argument("--baseline", default=DEFAULT_BASELINE)
    p_stat.add_argument("--run-file", default=DEFAULT_RUN)
    p_stat.add_argument("--history-file", default=DEFAULT_HISTORY)
    p_stat.add_argument("--max-baseline-age-days", type=float,
                        default=None, metavar="N")
    p_stat.add_argument(
        "--max-check-age-days", type=float, default=None, metavar="N",
        help="exit 1 if no completed check was recorded in the last N "
        "days (a dead-man's switch for the scheduled job)")
    p_stat.add_argument("--json", action="store_true")
    p_stat.set_defaults(func=cmd_status)

    return parser


def _harden_streams() -> None:
    """Never die with a traceback because the terminal cannot show a
    character (cp1252 or ASCII console, lone surrogate in a model
    answer): unencodable characters print as \\uXXXX escapes."""
    for stream in (sys.stdout, sys.stderr):
        try:
            getattr(stream, "reconfigure")(errors="backslashreplace")
        except (AttributeError, ValueError, OSError):
            pass


def main(argv: list[str] | None = None) -> int:
    _harden_streams()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.func in (cmd_index, cmd_history, cmd_status):
        # These only display stored files; a hand-edited or damaged
        # file must give a clear error, not a traceback.
        try:
            return args.func(args)
        except (TypeError, KeyError, ValueError, AttributeError,
                IndexError, OverflowError) as e:
            return _fail("a stored file has an unexpected shape "
                         f"({type(e).__name__}); inspect it directly or "
                         "restore it from a backup")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
