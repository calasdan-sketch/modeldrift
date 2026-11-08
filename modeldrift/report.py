"""Text/JSON drift reports and the local weekly index file.

The local index file (modeldrift-index.json) holds ONE NUMBER per
model per week: {model, week (ISO Monday), index, changed,
unchanged, errors}. It is computed locally from the user's own runs
— NOT a hosted service, NOT shared anywhere. The hosted PUBLIC
drift index (cross-customer probe data) is the long game, not v1.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

from . import __author__, __version__
from .baseline import FORMAT_VERSION
from .compare import index_exceeds
from .fsio import atomic_write_text, file_lock, load_json
from .formats import surfaces, surfaces_line
from .textsafe import safe_text


class CorruptIndexError(ValueError):
    """The local index file exists but is not readable JSON."""


def week_monday(day: date | None = None) -> str:
    """ISO week Monday (YYYY-MM-DD) for the given day (default today)."""
    day = day or date.today()
    return (day - timedelta(days=day.weekday())).isoformat()


def _u(text: object) -> str:
    """Untrusted text for a report line: control/bidi escaped, and
    any embedded newline turned into an indented continuation so
    model output can never forge a verdict line of its own."""
    return safe_text(text).replace("\n", "\n      | ")


def render_text(model: str, endpoint: str, index_info: dict,
                comparisons: list[dict], drift_threshold: float,
                probe_set_hash: str) -> str:
    """Human-readable drift report. UNCHANGED probes are one line each;
    CHANGED probes get their diff; ERRORs are loud, never hidden."""
    lines = [
        f"modeldrift report: {model}",
        f"endpoint: {endpoint}",
        f"probe set: {probe_set_hash[:12]}",
    ]
    if index_info["index"] is None:
        lines.append("drift index: n/a (no comparable probes)")
    else:
        lines.append(
            f"drift index: {index_info['index']:.2f} "
            f"({index_info['changed']} of {index_info['comparable']} "
            f"probes changed)"
        )
    if index_info.get("ci_low") is not None:
        lines.append(
            f"uncertainty: 95% interval {index_info['ci_low']:.1f}"
            f"-{index_info['ci_high']:.1f} on {index_info['comparable']} "
            "comparable probe(s) (Wilson; few probes = wide interval)"
        )
    unstable = index_info.get("unstable", 0)
    unconfirmed = index_info.get("unconfirmed", 0)
    lines.append(
        f"probes: {index_info['changed']} changed, "
        f"{index_info['unchanged']} unchanged, "
        f"{index_info['errors']} errored, "
        + (f"{unstable} unstable, " if unstable else "")
        + (f"{unconfirmed} unconfirmed, " if unconfirmed else "")
        + f"{index_info['total']} total"
    )
    if comparisons:
        lines.append(surfaces_line(comparisons))
    # Alert test on the full-precision index (see compare:
    # compute_index) — the displayed number is rounded, the
    # decision is not. Strict `>`: a threshold of 100 never
    # alerts, because the index cannot exceed 100.
    if index_info["index"] is not None and index_exceeds(index_info, drift_threshold):
        lines.append(f"DRIFT ALERT: index exceeds threshold {drift_threshold}")
    elif index_info["index"] is not None:
        lines.append(f"no drift alert (threshold {drift_threshold})")
    for comp in comparisons:
        pid, verdict = _u(comp["probe_id"]), comp["verdict"]
        if verdict == "UNCHANGED":
            lines.append(f"  UNCHANGED {pid} ({_u(comp['detail'])})")
        elif verdict == "ERROR":
            lines.append(f"  ERROR {pid}: {_u(comp['detail'])}")
        elif verdict == "UNSTABLE":
            lines.append(f"  UNSTABLE {pid}: {_u(comp['detail'])}")
        elif verdict == "UNCONFIRMED":
            lines.append(f"  UNCONFIRMED {pid}: {_u(comp['detail'])}")
        else:
            lines.append(f"  CHANGED {pid} ({_u(comp['detail'])})")
            for diff_line in comp["diff"]:
                lines.append(f"    {diff_line}")
            if not comp["diff"]:
                lines.append(f"    baseline: {_u(comp['baseline'])}")
                lines.append(f"    current:  {_u(comp['current'])}")
    # Every line may carry model output or endpoint text: escape
    # terminal control / bidi / invisible characters before display.
    return "\n".join(safe_text(line) for line in lines) + "\n"


def render_json(model: str, endpoint: str, index_info: dict,
                comparisons: list[dict], drift_threshold: float,
                probe_set_hash: str, alert: bool,
                extras: dict | None = None) -> dict:
    """One parseable object for the whole drift verdict."""
    doc = {
        "tool": {"name": "modeldrift", "version": __version__,
                 "author": __author__},
        "model": model,
        "endpoint": endpoint,
        "probe_set_hash": probe_set_hash,
        "drift_index": index_info["index"],
        "changed": index_info["changed"],
        "unchanged": index_info["unchanged"],
        "errors": index_info["errors"],
        "unstable": index_info.get("unstable", 0),
        "unconfirmed": index_info.get("unconfirmed", 0),
        "index_ci95": [index_info.get("ci_low"), index_info.get("ci_high")],
        "total": index_info["total"],
        "drift_threshold": drift_threshold,
        "alert": alert,
        "surfaces": surfaces(comparisons),
        "probes": comparisons,
    }
    if extras:
        doc.update(extras)
    return doc


def read_index(path: str | Path) -> dict:
    """Read the local index file; empty doc if missing.

    A corrupt file FAILS LOUD (CorruptIndexError) instead of
    silently returning empty: silently resetting the index would
    destroy the weekly history and hide the corruption. Callers
    that write (update_index) therefore never overwrite a corrupt
    file — the raise happens before any write.
    """
    p = Path(path)
    if not p.is_file():
        return {"format_version": FORMAT_VERSION, "entries": []}
    try:
        doc = load_json(p)
    except (OSError, ValueError) as e:
        raise CorruptIndexError(
            f"index file is corrupt (not readable JSON): {p}: {e}"
        )
    if not isinstance(doc, dict) or not isinstance(doc.get("entries"), list):
        raise CorruptIndexError(
            f"index file is corrupt (not an index document): {p}"
        )
    return doc


def update_index(path: str | Path, model: str, index_info: dict,
                 day: date | None = None, probe_set_hash: str | None = None,
                 endpoint: str | None = None) -> dict | None:
    """Upsert this week's entry for the model. Returns the entry, or
    None when no index could be computed (nothing comparable).

    Identity is (model, week, endpoint, probe-set hash): the same
    model checked against two endpoints (or two probe sets) in
    one week is TWO entries, not one overwriting the other —
    overwriting would silently merge incomparable numbers.
    Entries carry provenance (probe-set hash + endpoint) so future
    aggregation can filter to comparable runs: index numbers are
    only comparable across runs of the SAME probe set and endpoint.
    That provenance is the bridge to the future public index — the
    local file records what the public index will one day
    aggregate, with no data leaving the machine in v1. A corrupt
    existing file raises (see read_index) and is left untouched.
    """
    if index_info["index"] is None:
        return None
    # Read-modify-write under an exclusive lock + atomic replace:
    # two overlapping cron runs cannot lose each other's entry, and
    # a crash mid-write cannot leave a half-written (corrupt) file.
    with file_lock(path):
        return _update_index_locked(path, model, index_info, day,
                                    probe_set_hash, endpoint)


def _update_index_locked(path, model, index_info, day, probe_set_hash,
                         endpoint):
    doc = read_index(path)
    week = week_monday(day)
    entry = {
        "model": model,
        "week": week,
        "index": index_info["index"],
        "changed": index_info["changed"],
        "unchanged": index_info["unchanged"],
        "errors": index_info["errors"],
        "unstable": index_info.get("unstable", 0),
        "unconfirmed": index_info.get("unconfirmed", 0),
        "probes_total": index_info["total"],
        "ci_low": index_info.get("ci_low"),
        "ci_high": index_info.get("ci_high"),
    }
    if probe_set_hash:
        entry["probe_set_hash"] = probe_set_hash
    if endpoint:
        entry["endpoint"] = endpoint
    def same(e):
        return (e.get("model") == model and e.get("week") == week
                and e.get("endpoint") == endpoint
                and e.get("probe_set_hash") == probe_set_hash)
    # A later check in the same week replaces the entry's `index`
    # (latest wins) but must not erase a worse earlier result: keep
    # how many checks the week saw and the highest index among them.
    previous = [e for e in doc["entries"] if same(e)]
    prior_checks = max([e.get("checks", 1) for e in previous] or [0])
    prior_vals = [e.get("max_index", e.get("index")) for e in previous]
    entry["checks"] = prior_checks + 1
    entry["max_index"] = max([index_info["index"]] + [
        v for v in prior_vals if isinstance(v, (int, float))])
    entries = [e for e in doc["entries"] if not same(e)]
    entries.append(entry)
    entries.sort(key=lambda e: (e.get("model", ""), e.get("week", ""),
                                e.get("endpoint") or "",
                                e.get("probe_set_hash") or ""))
    doc["entries"] = entries
    atomic_write_text(
        path, json.dumps(doc, indent=2, sort_keys=True) + "\n")
    return entry


def render_index_text(doc: dict) -> str:
    """One number per model per week — June's design, local edition."""
    if not doc["entries"]:
        return "no index entries recorded yet\n"
    lines = ["modeldrift local index (one number per model per week):",
             "  (entries are comparable only when probe set + endpoint match)"]
    last_seen: dict = {}
    for e in doc["entries"]:
        key = (e.get("model"), e.get("endpoint"), e.get("probe_set_hash"))
        prev = last_seen.get(key)
        last_seen[key] = e
        trend = ""
        if prev is not None:
            trend = f" {e['index'] - prev['index']:+.2f} vs {prev['week']}"
        worst = ""
        if e.get("checks", 1) > 1 and e.get("max_index", e["index"]) > e["index"]:
            worst = (f", worst of {e['checks']} checks this week "
                     f"{e['max_index']:.2f}")
        short_hash = (e["probe_set_hash"][:12]
                      if e.get("probe_set_hash") else "unknown")
        endpoint = e.get("endpoint") or "unknown"
        lines.append(
            f"  {e['model']} week of {e['week']}: {e['index']:.2f}{trend}{worst} "
            f"({e['changed']}/{e['changed'] + e['unchanged']} probes changed"
            + (f", {e['errors']} errored" if e["errors"] else "")
            + (f", {e.get('unstable', 0)} unstable"
               if e.get("unstable", 0) else "")
            + (f", {e.get('unconfirmed', 0)} unconfirmed"
               if e.get("unconfirmed", 0) else "")
            + (f"; 95% interval {e['ci_low']:.1f}-{e['ci_high']:.1f}"
               if e.get("ci_low") is not None else "")
            + f"; probe set {short_hash}, endpoint {endpoint})"
        )
    return "\n".join(safe_text(line) for line in lines) + "\n"


def _csv_cell(value: object) -> str:
    """CSV cell, hardened against spreadsheet formula injection
    (a model name starting with = + - @ would otherwise execute)."""
    text = safe_text(value if value is not None else "")
    text = text.replace("\n", " ")
    if text[:1] in ("=", "+", "-", "@", "\t", "\r"):
        text = "'" + text
    if any(c in text for c in ',"'):
        text = '"' + text.replace('"', '""') + '"'
    return text


INDEX_CSV_COLUMNS = ("model", "week", "index", "max_index", "checks",
                     "changed", "unchanged", "errors", "unstable",
                     "unconfirmed", "probes_total", "ci_low", "ci_high",
                     "probe_set_hash", "endpoint")


def render_index_csv(doc: dict) -> str:
    rows = [",".join(INDEX_CSV_COLUMNS)]
    for e in doc["entries"]:
        rows.append(",".join(_csv_cell(e.get(c)) for c in INDEX_CSV_COLUMNS))
    return "\n".join(rows) + "\n"
