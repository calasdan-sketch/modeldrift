"""Text/JSON drift reports and the local weekly index file.

The local index file (modeldrift-index.json) holds ONE NUMBER per
model per week: {model, week (ISO Monday), index, changed,
unchanged, errors}. It is computed locally from the user's own runs
— NOT a hosted service, NOT shared anywhere. The hosted PUBLIC
drift index (cross-customer probe data) is the long game, not v1.
"""

from __future__ import annotations

import json
import os
import re
from datetime import date, timedelta
from pathlib import Path

from .baseline import FORMAT_VERSION
from .compare import index_exceeds


class CorruptIndexError(ValueError):
    """The local index file exists but is not readable JSON."""


def week_monday(day: date | None = None) -> str:
    """ISO week Monday (YYYY-MM-DD) for the given day (default today)."""
    day = day or date.today()
    return (day - timedelta(days=day.weekday())).isoformat()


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
    unstable = index_info.get("unstable", 0)
    lines.append(
        f"probes: {index_info['changed']} changed, "
        f"{index_info['unchanged']} unchanged, "
        f"{index_info['errors']} errored, "
        + (f"{unstable} unstable, " if unstable else "")
        + f"{index_info['total']} total"
    )
    # Alert test on the full-precision index (see compare:
    # compute_index) — the displayed number is rounded, the
    # decision is not. Strict `>`: a threshold of 100 never
    # alerts, because the index cannot exceed 100.
    if index_info["index"] is not None and index_exceeds(index_info, drift_threshold):
        lines.append(f"DRIFT ALERT: index exceeds threshold {drift_threshold}")
    elif index_info["index"] is not None:
        lines.append(f"no drift alert (threshold {drift_threshold})")
    for comp in comparisons:
        pid, verdict = comp["probe_id"], comp["verdict"]
        if verdict == "UNCHANGED":
            lines.append(f"  UNCHANGED {pid} ({comp['detail']})")
        elif verdict == "ERROR":
            lines.append(f"  ERROR {pid}: {comp['detail']}")
        elif verdict == "UNSTABLE":
            lines.append(f"  UNSTABLE {pid}: {comp['detail']}")
        else:
            lines.append(f"  CHANGED {pid} ({comp['detail']})")
            for diff_line in comp["diff"]:
                lines.append(f"    {diff_line}")
            if not comp["diff"]:
                lines.append(f"    baseline: {comp['baseline']}")
                lines.append(f"    current:  {comp['current']}")
    return "\n".join(lines) + "\n"


def _md_cell(text) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _md_fence(body: str, lang: str = "") -> list[str]:
    """Fenced block whose fence is longer than any backtick run inside."""
    longest = max((len(r) for r in re.findall(r"`+", body)), default=0)
    fence = "`" * max(3, longest + 1)
    return [fence + lang, body, fence]


def render_markdown(model: str, endpoint: str, index_info: dict,
                    comparisons: list[dict], drift_threshold: float,
                    probe_set_hash: str) -> str:
    """GitHub-flavoured summary (e.g. for $GITHUB_STEP_SUMMARY): the
    same verdict as render_text, with a CHANGED table and diffs in
    fenced blocks. ERROR and UNSTABLE probes are listed, never hidden."""
    if index_info["index"] is None:
        index_line = "n/a (no comparable probes)"
    else:
        index_line = (f"**{index_info['index']:.2f}** "
                      f"({index_info['changed']} of "
                      f"{index_info['comparable']} probes changed)")
    lines = [
        f"## modeldrift: {model}", "",
        f"- Endpoint: `{endpoint}`",
        f"- Probe set: `{probe_set_hash[:12]}`",
        f"- Drift index: {index_line}",
        f"- Probes: {index_info['changed']} changed, "
        f"{index_info['unchanged']} unchanged, {index_info['errors']} "
        f"errored, {index_info.get('unstable', 0)} unstable, "
        f"{index_info['total']} total",
    ]
    if index_info["index"] is not None and index_exceeds(index_info, drift_threshold):
        lines.append(f"- **DRIFT ALERT**: index exceeds threshold {drift_threshold}")
    elif index_info["index"] is not None:
        lines.append(f"- No drift alert (threshold {drift_threshold})")
    for verdict in ("CHANGED", "ERROR", "UNSTABLE"):
        rows = [c for c in comparisons if c["verdict"] == verdict]
        if not rows:
            continue
        lines += ["", f"### {verdict}", "", "| Probe | Detail |", "|---|---|"]
        lines += [f"| {_md_cell(c['probe_id'])} | {_md_cell(c['detail'])} |"
                  for c in rows]
        if verdict != "CHANGED":
            continue
        for c in rows:
            lines += ["", f"#### {c['probe_id']}", ""]
            if c["diff"]:
                lines += _md_fence("\n".join(c["diff"]), "diff")
            else:
                lines += _md_fence(f"baseline: {c['baseline']}\n"
                                   f"current:  {c['current']}")
    return "\n".join(lines) + "\n"


def render_json(model: str, endpoint: str, index_info: dict,
                comparisons: list[dict], drift_threshold: float,
                probe_set_hash: str, alert: bool) -> dict:
    """One parseable object for the whole drift verdict."""
    return {
        "model": model,
        "endpoint": endpoint,
        "probe_set_hash": probe_set_hash,
        "drift_index": index_info["index"],
        "changed": index_info["changed"],
        "unchanged": index_info["unchanged"],
        "errors": index_info["errors"],
        "unstable": index_info.get("unstable", 0),
        "total": index_info["total"],
        "drift_threshold": drift_threshold,
        "alert": alert,
        "probes": comparisons,
    }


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
        doc = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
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
        "probes_total": index_info["total"],
    }
    if probe_set_hash:
        entry["probe_set_hash"] = probe_set_hash
    if endpoint:
        entry["endpoint"] = endpoint
    entries = [
        e for e in doc["entries"]
        if not (e.get("model") == model and e.get("week") == week
                and e.get("endpoint") == endpoint
                and e.get("probe_set_hash") == probe_set_hash)
    ]
    entries.append(entry)
    entries.sort(key=lambda e: (e.get("model", ""), e.get("week", ""),
                                e.get("endpoint") or "",
                                e.get("probe_set_hash") or ""))
    doc["entries"] = entries
    p = Path(path)
    p.write_text(
        json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    os.chmod(p, 0o600)
    return entry


def render_index_text(doc: dict) -> str:
    """One number per model per week — June's design, local edition."""
    if not doc["entries"]:
        return "no index entries recorded yet\n"
    lines = ["modeldrift local index (one number per model per week):",
             "  (entries are comparable only when probe set + endpoint match)"]
    for e in doc["entries"]:
        short_hash = (e["probe_set_hash"][:12]
                      if e.get("probe_set_hash") else "unknown")
        endpoint = e.get("endpoint") or "unknown"
        lines.append(
            f"  {e['model']} week of {e['week']}: {e['index']:.2f} "
            f"({e['changed']}/{e['changed'] + e['unchanged']} probes changed"
            + (f", {e['errors']} errored" if e["errors"] else "")
            + (f", {e.get('unstable', 0)} unstable"
               if e.get("unstable", 0) else "")
            + f"; probe set {short_hash}, endpoint {endpoint})"
        )
    return "\n".join(lines) + "\n"
