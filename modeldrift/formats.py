"""CI-friendly renderings (Markdown, JUnit XML) and per-surface counts.

Everything here is derived from the same comparisons the text/JSON
report uses; none of it changes a verdict. All model/endpoint text is
untrusted: it is control/bidi-escaped first, then escaped for the
target format (Markdown: so a model answer cannot ping `@someone`,
inject links/HTML or break a table; XML: so output is always
well-formed, with characters XML 1.0 forbids replaced).
"""

from __future__ import annotations

import re
from xml.sax.saxutils import escape as _xml_escape
from xml.sax.saxutils import quoteattr as _xml_quoteattr

from . import __author__, __version__
from .compare import index_exceeds
from .textsafe import one_line

_SURFACE_RE = re.compile(r"[-_ .]?\d+$")
_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]<>()|#@!~&$:])")
_XML_BAD = re.compile("[\ud800-\udfff￾￿]")
DETAIL_LIMIT = 240


def surface_of(probe_id: str) -> str:
    """Probe family: `json-2` -> `json`. Display grouping only."""
    s = _SURFACE_RE.sub("", str(probe_id).strip().lower())
    return s or str(probe_id).lower()


def surfaces(comparisons: list[dict]) -> list[dict]:
    """Per-family counts, sorted: [{surface, changed, comparable,
    excluded}]. `excluded` = errored/unstable/unconfirmed probes."""
    acc: dict[str, dict] = {}
    for c in comparisons:
        row = acc.setdefault(surface_of(c["probe_id"]), {
            "surface": surface_of(c["probe_id"]), "changed": 0,
            "comparable": 0, "excluded": 0})
        if c["verdict"] == "CHANGED":
            row["changed"] += 1
            row["comparable"] += 1
        elif c["verdict"] == "UNCHANGED":
            row["comparable"] += 1
        else:
            row["excluded"] += 1
    return [acc[k] for k in sorted(acc)]


def surfaces_line(comparisons: list[dict]) -> str:
    rows = surfaces(comparisons)
    parts = []
    for r in rows:
        part = f"{r['surface']} {r['changed']}/{r['comparable']}"
        if r["excluded"]:
            part += f" (+{r['excluded']} excluded)"
        parts.append(part)
    return "by surface (changed/comparable): " + ", ".join(parts)


def _md(text: object, limit: int = DETAIL_LIMIT) -> str:
    """Untrusted text as an inline code span. Inside a code span
    GitHub-flavoured Markdown does not interpret @mentions, #refs,
    links, autolinks, HTML or emphasis, so a model answer cannot ping
    a user or inject markup. Backticks become ' (they would end the
    span) and pipes are escaped (they would end a table cell)."""
    s = one_line(text)
    if len(s) > limit:
        s = s[:limit] + "..."
    s = s.replace("`", "'").replace("|", "\\|").strip()
    return f"`{s}`" if s else "-"


def render_markdown(model: str, endpoint: str, index_info: dict,
                    comparisons: list[dict], drift_threshold: float,
                    probe_set_hash: str) -> str:
    idx = index_info["index"]
    alert = idx is not None and index_exceeds(index_info, drift_threshold)
    head = ("DRIFT ALERT" if alert else
            "no verdict" if idx is None else "no drift alert")
    lines = [
        f"### modeldrift: {head}", "",
        f"- model: {_md(model)}",
        f"- endpoint: {_md(endpoint)}",
        f"- probe set: {_md(probe_set_hash[:12])}",
        "- drift index: " + ("n/a" if idx is None else
                             f"{idx:.2f} ({index_info['changed']} of "
                             f"{index_info['comparable']} comparable probes "
                             "changed)"),
    ]
    if index_info.get("ci_low") is not None:
        lines.append(f"- 95% interval: {index_info['ci_low']:.1f}-"
                     f"{index_info['ci_high']:.1f} (Wilson)")
    lines += ["", "| probe | verdict | detail |", "| --- | --- | --- |"]
    for c in comparisons:
        lines.append(f"| {_md(c['probe_id'], 80)} | {c['verdict']} | "
                     f"{_md(c.get('detail', ''))} |")
    lines += ["", _md(surfaces_line(comparisons), 400), ""]
    return "\n".join(lines)


def _x(text: object, limit: int = 2000) -> str:
    s = _XML_BAD.sub("?", one_line(text))
    return s[:limit]


def render_junit(model: str, endpoint: str, index_info: dict,
                 comparisons: list[dict], drift_threshold: float,
                 probe_set_hash: str) -> str:
    """JUnit XML: CHANGED -> failure, ERROR -> error, UNSTABLE and
    UNCONFIRMED -> skipped (they are excluded from the index too)."""
    failures = sum(c["verdict"] == "CHANGED" for c in comparisons)
    errors = sum(c["verdict"] == "ERROR" for c in comparisons)
    skipped = sum(c["verdict"] in ("UNSTABLE", "UNCONFIRMED")
                  for c in comparisons)
    idx = index_info["index"]
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           f'<testsuite name="modeldrift" tests="{len(comparisons)}" '
           f'failures="{failures}" errors="{errors}" skipped="{skipped}">',
           "  <properties>",
           f"    <property name=\"generator\" value={_xml_quoteattr(f'modeldrift {__version__} ({__author__})')}/>",
           f"    <property name={_xml_quoteattr(_x('model'))} "
           f"value={_xml_quoteattr(_x(model))}/>",
           f"    <property name={_xml_quoteattr('endpoint')} "
           f"value={_xml_quoteattr(_x(endpoint))}/>",
           f"    <property name={_xml_quoteattr('probe_set')} "
           f"value={_xml_quoteattr(_x(probe_set_hash[:12]))}/>",
           f"    <property name={_xml_quoteattr('drift_index')} "
           f"value={_xml_quoteattr('n/a' if idx is None else f'{idx:.2f}')}/>",
           f"    <property name={_xml_quoteattr('alert')} "
           f"value={_xml_quoteattr(str(idx is not None and index_exceeds(index_info, drift_threshold)).lower())}/>",
           "  </properties>"]
    cls = _xml_quoteattr(_x(model, 200))
    for c in comparisons:
        name = _xml_quoteattr(_x(c["probe_id"], 200))
        detail = _x(c.get("detail", ""))
        msg = _xml_quoteattr(detail)
        v = c["verdict"]
        head = f'  <testcase classname={cls} name={name}'
        if v == "UNCHANGED":
            out.append(head + "/>")
        elif v == "CHANGED":
            # One escaped line per diff line: the failure body keeps
            # its line structure, and no line can carry a control
            # character (each is flattened by _x).
            body = _xml_escape("\n".join(
                _x(line, 400) for line in (c.get("diff") or [])[:40]))
            out += [head + ">",
                    f'    <failure type="CHANGED" message={msg}>{body}</failure>',
                    "  </testcase>"]
        elif v == "ERROR":
            out += [head + ">",
                    f'    <error type="ERROR" message={msg}/>', "  </testcase>"]
        else:
            out += [head + ">", f"    <skipped message={msg}/>",
                    "  </testcase>"]
    out.append("</testsuite>")
    return "\n".join(out) + "\n"


VERDICTS = ("UNCHANGED", "CHANGED", "UNSTABLE", "UNCONFIRMED", "ERROR")


def _prom_label(text: object, limit: int = 120) -> str:
    """Prometheus text-format label value: control/bidi characters
    are escaped first, then backslash and double quote."""
    s = one_line(text)[:limit]
    return s.replace("\\", "\\\\").replace('"', '\\"')


def render_prometheus(model: str, endpoint: str, index_info: dict,
                      comparisons: list[dict], drift_threshold: float,
                      probe_set_hash: str) -> str:
    """Prometheus text exposition format (0.0.4), for the node_exporter
    textfile collector or a Pushgateway you run yourself. modeldrift
    never contacts either. The endpoint is deliberately NOT a label
    (URLs can carry credentials and would explode cardinality); the
    model and a 12-character probe-set hash are."""
    idx = index_info["index"]
    alert = idx is not None and index_exceeds(index_info, drift_threshold)
    base = (f'model="{_prom_label(model)}",'
            f'probe_set="{_prom_label(probe_set_hash[:12])}"')
    lines = [
        "# HELP modeldrift_alert 1 when the drift index exceeds the "
        "threshold, else 0.",
        "# TYPE modeldrift_alert gauge",
        f"modeldrift_alert{{{base}}} {1 if alert else 0}",
        "# HELP modeldrift_verdict_available 1 when at least one probe "
        "was comparable (a drift index exists).",
        "# TYPE modeldrift_verdict_available gauge",
        f"modeldrift_verdict_available{{{base}}} {0 if idx is None else 1}",
    ]
    if idx is not None:
        lines += [
            "# HELP modeldrift_drift_index Percent of comparable probes "
            "that changed (0-100).",
            "# TYPE modeldrift_drift_index gauge",
            f"modeldrift_drift_index{{{base}}} {idx:.2f}",
        ]
        if index_info.get("ci_low") is not None:
            lines += [
                "# HELP modeldrift_drift_index_ci95 95% Wilson interval "
                "bound on the drift index.",
                "# TYPE modeldrift_drift_index_ci95 gauge",
                f'modeldrift_drift_index_ci95{{{base},bound="low"}} '
                f"{index_info['ci_low']:.2f}",
                f'modeldrift_drift_index_ci95{{{base},bound="high"}} '
                f"{index_info['ci_high']:.2f}",
            ]
    counts = {v: 0 for v in VERDICTS}
    for c in comparisons:
        if c["verdict"] in counts:
            counts[c["verdict"]] += 1
    lines += ["# HELP modeldrift_probes Probes by verdict.",
              "# TYPE modeldrift_probes gauge"]
    for v in VERDICTS:
        lines.append(f'modeldrift_probes{{{base},verdict="{v}"}} {counts[v]}')
    lines += ["# HELP modeldrift_probe_changed 1 when this probe is CHANGED.",
              "# TYPE modeldrift_probe_changed gauge"]
    for c in comparisons:
        lines.append(
            f'modeldrift_probe_changed{{{base},'
            f'probe="{_prom_label(c["probe_id"], 80)}"}} '
            f'{1 if c["verdict"] == "CHANGED" else 0}')
    return "\n".join(lines) + "\n"
