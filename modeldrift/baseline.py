"""Baseline and run-file storage (local JSON files, no keys ever).

Baseline identity is (model, endpoint, probe-set hash). A check
against a baseline with a different model, endpoint, or probe-set
hash is an ERROR, never a drift verdict — that is the honesty
contract: never claim drift from a changed probe set, changed
params, or a different model/endpoint.

Baseline files store probe OUTPUTS (model text), never API keys.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from .fsio import atomic_write_text

FORMAT_VERSION = 1


class BaselineError(ValueError):
    """Missing, corrupt, or mismatched baseline/run file."""


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _write_json(path: Path, doc: dict) -> None:
    # Baselines and runs hold model outputs (potentially sensitive
    # eval text); they are written owner-only, whatever the umask.
    atomic_write_text(path, json.dumps(doc, indent=2, sort_keys=True) + "\n")


def _read_json(path: Path, what: str) -> dict:
    if not path.is_file():
        raise BaselineError(f"{what} file not found: {path}")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise BaselineError(f"cannot read {what} file {path}: {e}")
    if not isinstance(doc, dict):
        raise BaselineError(f"{what} file is not a JSON object: {path}")
    return doc


def build_baseline(model: str, endpoint: str, probe_set_hash: str,
                   probe_set_version: int, results: list[dict]) -> dict:
    """Build a baseline document. Caller guarantees no errored or
    unstable probes. Consensus outputs are stored, plus the samples
    they came from (transparency; comparison uses "output" only,
    so old output-only baselines still compare fine)."""
    entries = []
    for r in results:
        entry = {"probe_id": r["probe_id"], "output": r["output"]}
        if r.get("samples"):
            entry["samples"] = r["samples"]
        if r.get("attempt_errors"):
            entry["attempt_errors"] = r["attempt_errors"]
        # Consensus fingerprint + length, when the run captured
        # them: the fingerprint lets a later check warn on a
        # provider-side model rotation even if outputs are stable.
        if r.get("system_fingerprint"):
            entry["system_fingerprint"] = r["system_fingerprint"]
        if r.get("output_length") is not None:
            entry["output_length"] = r["output_length"]
        if r.get("resolved_model"):
            entry["resolved_model"] = r["resolved_model"]
        if r.get("finish_reason"):
            entry["finish_reason"] = r["finish_reason"]
        entries.append(entry)
    return {
        "format_version": FORMAT_VERSION,
        "model": model,
        "endpoint": endpoint.rstrip("/"),
        "probe_set_hash": probe_set_hash,
        "probe_set_version": probe_set_version,
        "created_at": _utcnow(),
        "results": entries,
    }


def write_baseline(path: str | Path, baseline: dict, force: bool = False) -> None:
    """Write a baseline; refuse to overwrite unless force=True.

    A forced overwrite first renames the existing file to a .bak
    copy (timestamped if a .bak already exists), so a re-baseline
    never silently destroys the only record of what "normal" was.
    """
    p = Path(path)
    if p.exists() and not force:
        raise BaselineError(
            f"baseline already exists: {p} (re-run with --force to replace)"
        )
    if p.exists() and force:
        backup = Path(str(p) + ".bak")
        if backup.exists():
            stamp = _utcnow().replace(":", "-")
            backup = Path(str(p) + f".{stamp}.bak")
        p.replace(backup)
    _write_json(p, baseline)


def read_baseline(path: str | Path) -> dict:
    """Read and minimally validate a baseline file."""
    doc = _read_json(Path(path), "baseline")
    for field in ("model", "endpoint", "probe_set_hash", "results"):
        if field not in doc:
            raise BaselineError(f"baseline file is missing {field!r}: {path}")
    if not isinstance(doc["results"], list):
        raise BaselineError(f"baseline 'results' must be a list: {path}")
    return doc


def check_identity(baseline: dict, model: str, endpoint: str,
                   probe_set_hash: str) -> None:
    """Raise BaselineError unless model+endpoint+hash all match.

    Each mismatch gets its own message so the fix is obvious.
    """
    if baseline["model"] != model:
        raise BaselineError(
            f"model mismatch: baseline is for {baseline['model']!r}, "
            f"you asked for {model!r} — record a new baseline for "
            "this model instead of comparing across models"
        )
    if baseline["endpoint"].rstrip("/") != endpoint.rstrip("/"):
        raise BaselineError(
            f"endpoint mismatch: baseline is for {baseline['endpoint']!r}, "
            f"you asked for {endpoint.rstrip('/')!r} — record a new "
            "baseline for this endpoint instead"
        )
    if baseline["probe_set_hash"] != probe_set_hash:
        raise BaselineError(
            "probe set changed since the baseline was recorded "
            "(different hash) — changing the probe set starts a NEW "
            "baseline, never a drift verdict; re-run `modeldrift "
            "baseline --force` to start one"
        )


def build_run(model: str, endpoint: str, probe_set_hash: str,
              results: list[dict], confirmation: dict | None = None) -> dict:
    """Build a last-run document (outputs + errors, for `report`).

    `confirmation` ({"scope", "alpha", "samples", "results"}) is
    stored so `report` can replay confirmed / unconfirmed verdicts
    without calling the endpoint."""
    doc = {
        "format_version": FORMAT_VERSION,
        "model": model,
        "endpoint": endpoint.rstrip("/"),
        "probe_set_hash": probe_set_hash,
        "recorded_at": _utcnow(),
        "results": results,
    }
    if confirmation:
        doc["confirmation"] = confirmation
    return doc


def write_run(path: str | Path, run: dict) -> None:
    """Write (overwrite) the last-run file."""
    _write_json(Path(path), run)


def read_run(path: str | Path) -> dict:
    """Read and minimally validate a last-run file."""
    doc = _read_json(Path(path), "run")
    for field in ("model", "endpoint", "probe_set_hash", "results"):
        if field not in doc:
            raise BaselineError(f"run file is missing {field!r}: {path}")
    return doc
