"""Append-only, hash-chained check history (an audit trail).

The weekly index keeps ONE entry per (model, week, endpoint, probe
set); a clean re-check later in the week overwrites that entry, and
the run file holds only the latest run. Neither can answer "what did
every check say, and when?" — the question an auditor or an
incident review asks. This log can: one JSON line per check (alerts,
clean runs AND no-verdict runs), each line carrying the SHA-256 of
the previous line.

What the chain gives you, honestly: it detects an edited, deleted or
re-ordered line in the middle of the file (`modeldrift history
--verify`). It does NOT stop someone who rewrites the whole file and
recomputes every hash, and truncating the newest lines is only
detectable if you keep the latest hash elsewhere (`history --verify`
prints it). It is tamper-EVIDENT, not tamper-proof, and holds
measurements only: no outputs, no keys.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from .fsio import file_lock

GENESIS = "0" * 64
SCHEMA = 1
_MAX_LINE_BYTES = 64 * 1024


class HistoryError(ValueError):
    """The history file is unreadable or its chain is broken."""


def _canon(record: dict) -> str:
    return json.dumps(record, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True)


def line_hash(record: dict) -> str:
    body = {k: v for k, v in record.items() if k != "hash"}
    return hashlib.sha256(_canon(body).encode("ascii")).hexdigest()


def _parse(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    records = []
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise HistoryError(f"cannot read history file {path}: {e}")
    for n, raw in enumerate(text.split("\n"), 1):
        if not raw.strip():
            continue
        if len(raw) > _MAX_LINE_BYTES:
            raise HistoryError(f"{path}: line {n} is implausibly long")
        try:
            rec = json.loads(raw)
        except (json.JSONDecodeError, RecursionError) as e:
            raise HistoryError(f"{path}: line {n} is not JSON: "
                               f"{type(e).__name__}")
        if not isinstance(rec, dict):
            raise HistoryError(f"{path}: line {n} is not an object")
        records.append(rec)
    return records


def read(path: str | Path) -> list[dict]:
    """All records (chain NOT verified; see verify)."""
    return _parse(Path(path))


def verify(path: str | Path) -> dict:
    """Walk the chain. Returns {ok, count, last_hash, problems}."""
    p = Path(path)
    try:
        records = _parse(p)
    except HistoryError as e:
        return {"ok": False, "count": 0, "last_hash": None,
                "problems": [str(e)]}
    problems = []
    prev = GENESIS
    for i, rec in enumerate(records, 1):
        if rec.get("prev") != prev:
            problems.append(f"record {i}: broken link (prev hash does "
                            "not match the record before it)")
        if rec.get("hash") != line_hash(rec):
            problems.append(f"record {i}: content does not match its hash")
        if rec.get("seq") != i:
            problems.append(f"record {i}: sequence number is "
                            f"{rec.get('seq')!r}, expected {i}")
        if isinstance(rec.get("hash"), str):
            prev = rec["hash"]
    last = records[-1].get("hash") if records else None
    return {"ok": not problems, "count": len(records),
            "last_hash": last, "problems": problems}


def append(path: str | Path, record: dict) -> dict:
    """Append one record under a lock; refuses a broken chain.

    Fails closed: if the existing file does not verify, nothing is
    written (appending to a tampered log would launder it).
    """
    p = Path(path)
    with file_lock(p):
        status = verify(p)
        if not status["ok"]:
            raise HistoryError(
                f"history file {p} failed verification, nothing "
                f"appended: {status['problems'][0]}")
        rec = dict(record)
        rec["schema"] = SCHEMA
        rec["seq"] = status["count"] + 1
        rec["prev"] = status["last_hash"] or GENESIS
        rec["hash"] = line_hash(rec)
        data = (_canon(rec) + "\n").encode("ascii")
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND
                     | getattr(os, "O_BINARY", 0), 0o600)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        return rec
