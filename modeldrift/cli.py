"""modeldrift CLI — provider-side model drift monitor.

Commands:
  init      write an example probe set (modeldrift-probes.json)
  probe     run a probe set once and print outputs (inspection)
  baseline  record baseline outputs for a model + endpoint
  check     re-run, compare, report drift; the gate/alert
  report    re-render the last check from stored files (no endpoint call)
  index     show the local weekly index (one number per model per week)
  calibrate run the probe set N times and report per-probe noise (no files)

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
import statistics
import sys
from pathlib import Path

from . import __version__
from . import baseline as basemod
from . import compare as comparemod
from . import report as reportmod
from .client import (
    EndpointError,
    OpenAIClient,
    STYLES,
    default_key_env,
    detect_style,
    resolve_api_key,
    run_probes,
    sanitize_endpoint,
)
from .compare import _strip_json_fence, index_exceeds, normalize
from .probes import EXAMPLE_PROBES, ProbeError, load_probe_set

DEFAULT_PROBES = "./modeldrift-probes.json"
DEFAULT_BASELINE = "./modeldrift-baseline.json"
DEFAULT_RUN = "./modeldrift-last-run.json"
DEFAULT_INDEX = "./modeldrift-index.json"
DEFAULT_ENDPOINT = "http://127.0.0.1:11434/v1"
DEFAULT_API_KEY_ENV = "OPENAI_API_KEY"
DEFAULT_TIMEOUT = 120
DEFAULT_DRIFT_THRESHOLD = 0.0


def _fail(message: str) -> int:
    print(f"modeldrift: error: {message}", file=sys.stderr)
    return 2


def _load_probes(path: str):
    """Return (probe_set, None) on success, (None, message) on failure."""
    try:
        return load_probe_set(path), None
    except ProbeError as e:
        return None, str(e)


def _build_client(args) -> OpenAIClient | None:
    style = detect_style(args.endpoint, args.api_style)
    env = args.api_key_env or default_key_env(style)
    try:
        key = resolve_api_key(args.endpoint, env)
    except EndpointError as e:
        print(f"modeldrift: error: {e}", file=sys.stderr)
        return None
    return OpenAIClient(args.endpoint, key, timeout=args.timeout,
                        style=style)


def _run_or_fail(client: OpenAIClient, model: str, probes: list[dict]):
    """Run probes; return (raw_results, full_failures).

    Raw results carry samples + per-attempt errors. A probe counts
    as a full failure only when ZERO samples succeeded — partial
    failures still yield a consensus (noted loudly, not hidden).
    Full failures are errors, never drift.
    """
    results = run_probes(client, model, probes)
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


def _median_chars(entry: dict) -> float:
    return statistics.median(
        len(x) for x in (entry.get("samples") or [entry["output"]]))


def _length_warnings(baseline: dict, resolved: list[dict]) -> list[dict]:
    """Probes whose median output length moved by more than 2x
    either way since the baseline. Informational only: verbosity is
    not drift, so this never touches the verdict, index, or exit."""
    base_by_id = {r["probe_id"]: r for r in baseline.get("results", [])}
    warnings = []
    for entry in resolved:
        base = base_by_id.get(entry["probe_id"])
        if not base or "error" in entry:
            continue
        old, new = _median_chars(base), _median_chars(entry)
        if old and (new / old > 2.0 or new / old < 0.5):
            warnings.append({"probe_id": entry["probe_id"],
                             "baseline_chars": old, "current_chars": new})
            print(f"WARNING length shift {entry['probe_id']}: {old:g} -> "
                  f"{new:g} chars (informational, not drift)",
                  file=sys.stderr)
    return warnings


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


def _print_verdict(args, model, endpoint, index_info, comparisons,
                   probe_set_hash, alert, extra=None) -> None:
    """Print the verdict as text, JSON (--json / --format json), or
    GitHub-flavoured markdown (--format markdown)."""
    fmt = "json" if args.json else args.format
    if fmt == "json":
        print(json.dumps(reportmod.render_json(
            model, endpoint, index_info, comparisons, args.drift_threshold,
            probe_set_hash, alert,
        ) | (extra or {}), indent=2))
        return
    render = (reportmod.render_markdown if fmt == "markdown"
              else reportmod.render_text)
    print(render(model, endpoint, index_info, comparisons,
                 args.drift_threshold, probe_set_hash), end="")
    if fmt == "text":
        if alert:
            print("verdict: needs attention - review the CHANGED probes above; "
                  "if the change is expected, record a new baseline: "
                  f"modeldrift baseline --force --model {model} --endpoint <url>")
        elif index_info["index"] is not None:
            print("verdict: ok - no drift alert.")


def cmd_init(args) -> int:
    path = Path(args.probes)
    if path.exists() and not args.force:
        return _fail(
            f"probe file already exists: {path} (re-run with --force)"
        )
    path.write_text(
        json.dumps(EXAMPLE_PROBES, indent=2) + "\n", encoding="utf-8"
    )
    print(f"wrote standard probe set: {path} ({len(EXAMPLE_PROBES['probes'])} probes)")
    print("next: modeldrift baseline --model <model> --endpoint <url>")
    return 0


def cmd_probe(args) -> int:
    loaded = _load_probes(args.probes)
    if loaded[0] is None:
        return _fail(loaded[1])
    probe_set = loaded[0]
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
            if "error" in entry:
                print(f"--- {entry['probe_id']} ---\nERROR: {entry['error']}")
            elif entry.get("stable") is False:
                print(f"--- {entry['probe_id']} ---\n"
                      f"UNSTABLE: samples disagree — no consensus\n"
                      f"{entry['output']}")
            else:
                print(f"--- {entry['probe_id']} ---\n{entry['output']}")
    _warn_partial_errors(results)
    if failures:
        for pid, msg in failures:
            print(f"modeldrift: error: probe {pid}: {msg}", file=sys.stderr)
        return 2
    return 0


def cmd_baseline(args) -> int:
    loaded = _load_probes(args.probes)
    if loaded[0] is None:
        return _fail(loaded[1])
    probe_set = loaded[0]
    _warn_single_sample_probes(probe_set["probes"])
    client = _build_client(args)
    if client is None:
        return 2
    results, failures = _run_or_fail(client, args.model, probe_set["probes"])
    if failures:
        for pid, msg in failures:
            print(f"modeldrift: error: probe {pid}: {msg}", file=sys.stderr)
        return _fail("refusing to write a partial baseline (endpoint errors)")
    resolved = comparemod.resolve_run_entries(probe_set["probes"], results)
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
                doc = json.loads(_strip_json_fence(entry["output"]))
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
    if args.json:
        print(json.dumps({
            "baseline": args.baseline, "model": args.model,
            "endpoint": display_endpoint.rstrip("/"),
            "probe_set_hash": probe_set["hash"],
            "probes": len(resolved),
        }, indent=2))
    else:
        print(
            f"baseline written: {args.baseline} "
            f"({len(resolved)} probes, model {args.model}, "
            f"probe set {probe_set['hash'][:12]})"
        )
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


def cmd_check(args) -> int:
    loaded = _load_probes(args.probes)
    if loaded[0] is None:
        return _fail(loaded[1])
    threshold_error = _validate_threshold(args)
    if threshold_error is not None:
        return threshold_error
    probe_set = loaded[0]
    _warn_single_sample_probes(probe_set["probes"])
    display_endpoint = sanitize_endpoint(args.endpoint)
    try:
        baseline = basemod.read_baseline(args.baseline)
        basemod.check_identity(
            baseline, args.model, display_endpoint, probe_set["hash"]
        )
    except basemod.BaselineError as e:
        return _fail(str(e))
    client = _build_client(args)
    if client is None:
        return 2
    results, _failures = _run_or_fail(client, args.model, probe_set["probes"])
    resolved = comparemod.resolve_run_entries(probe_set["probes"], results)
    comparisons = comparemod.compare_all(
        probe_set["probes"], baseline["results"], resolved
    )
    exit_code, index_info, alert = _verdict_and_report(
        args, probe_set, baseline, comparisons
    )
    _warn_fingerprint_changes(baseline, resolved)
    length_warnings = _length_warnings(baseline, resolved)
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
        _print_verdict(args, args.model, display_endpoint.rstrip("/"),
                       index_info, comparisons, probe_set["hash"], False,
                       {"length_warnings": length_warnings})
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
        args.model, display_endpoint, probe_set["hash"], results
    )
    basemod.write_run(args.run_file, run)
    try:
        reportmod.update_index(
            args.index_file, args.model, index_info,
            probe_set_hash=probe_set["hash"], endpoint=display_endpoint,
        )
    except reportmod.CorruptIndexError as e:
        return _fail(str(e))
    _warn_partial_errors(results)
    _print_verdict(args, args.model, display_endpoint.rstrip("/"),
                   index_info, comparisons, probe_set["hash"], alert,
                   {"length_warnings": length_warnings})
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
    index_info = comparemod.compute_index(comparisons)
    alert = (
        index_info["index"] is not None
        and index_exceeds(index_info, args.drift_threshold)
    )
    # Legacy baselines may store a raw (userinfo-bearing) endpoint;
    # sanitize defensively at render time.
    display_endpoint = sanitize_endpoint(baseline["endpoint"])
    _print_verdict(args, baseline["model"], display_endpoint, index_info,
                   comparisons, baseline["probe_set_hash"], alert)
    return 0  # report never fails the run — it re-renders a verdict


def cmd_calibrate(args) -> int:
    """Noise profile: run the probe set N times, write nothing.

    Per probe, a run is stable when its majority consensus exists
    and matches (by the probe's own rule) the modal consensus
    across all runs. Below N/N stable runs, the probe is UNSTABLE
    on this provider: drift checks on it will be noisy.
    """
    if not 2 <= args.runs <= 10:
        return _fail("--runs must be between 2 and 10")
    loaded = _load_probes(args.probes)
    if loaded[0] is None:
        return _fail(loaded[1])
    probes = loaded[0]["probes"]
    client = _build_client(args)
    if client is None:
        return 2
    counts = sorted({p.get("samples", 1) for p in probes})
    per_run = sum(p.get("samples", 1) for p in probes)
    samples_label = (str(counts[0]) if len(counts) == 1
                     else f"{counts[0]}-{counts[-1]}")
    print(f"modeldrift: calibrate: {len(probes)} probes x {samples_label} "
          f"samples x {args.runs} runs = {per_run * args.runs} calls",
          file=sys.stderr)
    runs = []
    for _ in range(args.runs):
        results, failures = _run_or_fail(client, args.model, probes)
        if failures:
            for pid, msg in failures:
                print(f"modeldrift: error: probe {pid}: {msg}",
                      file=sys.stderr)
            return 2
        runs.append(comparemod.resolve_run_entries(probes, results))
    report = []
    for i, probe in enumerate(probes):
        entries = [run[i] for run in runs]
        groups: dict = {}
        for e in entries:
            if e.get("stable") is not False:
                groups.setdefault(normalize(e["output"]), []).append(e)
        stable_runs = 0
        if groups:
            modal = max(groups.values(), key=len)[0]["output"]
            stable_runs = sum(
                1 for e in entries if e.get("stable") is not False
                and comparemod.compare_probe(probe, modal, e)["verdict"]
                == "UNCHANGED"
            )
        report.append({"probe_id": probe["id"], "stable_runs": stable_runs,
                       "runs": args.runs,
                       "unstable": stable_runs < args.runs})
    if args.json:
        print(json.dumps({
            "model": args.model,
            "endpoint": sanitize_endpoint(args.endpoint).rstrip("/"),
            "runs": args.runs, "calls": per_run * args.runs,
            "probes": report,
        }, indent=2))
    else:
        for r in report:
            print(f"  {r['probe_id']}: {r['stable_runs']}/{r['runs']} runs "
                  "stable" + (" - UNSTABLE on this provider"
                              if r["unstable"] else ""))
    return 0


def cmd_index(args) -> int:
    try:
        doc = reportmod.read_index(args.index_file)
    except reportmod.CorruptIndexError as e:
        return _fail(str(e))
    if args.json:
        print(json.dumps(doc, indent=2))
    else:
        print(reportmod.render_index_text(doc), end="")
    return 0


def _common_endpoint(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--probes", default=DEFAULT_PROBES)
    parser.add_argument("--endpoint", default=DEFAULT_ENDPOINT)
    parser.add_argument("--model", required=True)
    parser.add_argument(
        "--api-key-env", default=None,
        help=f"environment variable holding the key (default "
        f"{DEFAULT_API_KEY_ENV}, or ANTHROPIC_API_KEY for Anthropic)")
    parser.add_argument(
        "--api-style", choices=STYLES, default="auto",
        help="auto (default): Anthropic Messages API for "
        "api.anthropic.com, OpenAI-compatible otherwise")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    parser.add_argument("--json", action="store_true")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="modeldrift",
        description="Provider-side model drift monitor: fixed probe set, "
        "fixed evals, drift alerts with diffs.",
    )
    parser.add_argument("--version", action="version", version=__version__)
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
    p_check.add_argument("--format", choices=["text", "json", "markdown"],
                         default="text",
                         help="output format (--json is the same as "
                         "--format json)")
    p_check.set_defaults(func=cmd_check)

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
    p_report.add_argument("--format", choices=["text", "json", "markdown"],
                          default="text",
                          help="output format (--json is the same as "
                          "--format json)")
    p_report.set_defaults(func=cmd_report)

    p_cal = sub.add_parser(
        "calibrate", help="run probes N times, report noise (no files)"
    )
    _common_endpoint(p_cal)
    p_cal.add_argument("--runs", type=int, default=3,
                       help="how many full probe-set runs (2-10)")
    p_cal.set_defaults(func=cmd_calibrate)

    p_index = sub.add_parser(
        "index", help="show the local weekly index"
    )
    p_index.add_argument("--index-file", default=DEFAULT_INDEX)
    p_index.add_argument("--json", action="store_true")
    p_index.set_defaults(func=cmd_index)

    return parser


def main(argv: list[str] | None = None) -> int:
    # Windows pipes/redirects default to cp1252; model outputs shown in
    # diffs can hold any character, so emit UTF-8 instead of crashing.
    for stream in (sys.stdout, sys.stderr):
        enc = (getattr(stream, "encoding", None) or "").lower().replace("-", "")
        if enc != "utf8" and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
