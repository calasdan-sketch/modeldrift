"""Mutation-style sanity check: break one key condition at a time and
confirm the test suite notices.

Each mutation is applied to a COPY of the package in a scratch
directory (your working tree is never touched), then a fast subset of
the tests runs. A mutation that still passes is a SURVIVOR: either a
test gap or an equivalent mutation, and it is listed for a human.

Run:  python benchmarks/mutation_check.py [--keep]
No network, no API, no cost. Takes a few minutes.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# (file, old text, new text, why it matters)
MUTATIONS = [
    ("compare.py", "return raw is not None and raw > threshold",
     "return raw is not None and raw >= threshold",
     "alert threshold must be strict >"),
    ("compare.py", "return p_value, p_value <= alpha",
     "return p_value, p_value < alpha",
     "confirmation rejects at <= alpha"),
    ("compare.py", "return (b + 1) / (len(samples) + 2)",
     "return b / len(samples)",
     "Laplace smoothing of the null rate"),
    ("compare.py", "comparable = changed + unchanged\n",
     "comparable = changed + unchanged + errors\n",
     "errors must not count as comparable"),
    ("compare.py", "max(centre + half, phat)", "centre + half",
     "Wilson upper bound must not fall below the estimate (k == n)"),
    ("compare.py", 'return verdict["verdict"] == "UNCHANGED"',
     'return verdict["verdict"] != "UNCHANGED"',
     "a sample conforms when the probe says UNCHANGED"),
    ("confirm.py", "outcome, bound = True, worst",
     "outcome, bound = False, worst",
     "early rejection means CONFIRMED"),
    ("history.py", 'if rec.get("prev") != prev:', "if False:",
     "chain links must be checked"),
    ("history.py", 'if rec.get("seq") != i:', "if False:",
     "sequence numbers must be checked"),
    ("textsafe.py", '{"Cc", "Cf", "Cs", "Co", "Zl", "Zp"}',
     '{"Cc", "Cf", "Co", "Zl", "Zp"}',
     "lone surrogates must be escaped"),
    ("formats.py", '.replace("|", "\\\\|")', "",
     "pipes must not end a Markdown table cell"),
    ("formats.py", "replace('\"', '\\\\\"')", "replace('\"', '\"')",
     "Prometheus label quotes must be escaped"),
    ("cli.py", '(errors="backslashreplace")', '(errors="strict")',
     "console must never raise on unprintable text"),
    ("cli.py", "return (1 if alert else 0), index_info, alert",
     "return 0, index_info, alert",
     "alert must set exit code 1"),
]

TESTS = ["tests/test_compare.py", "tests/test_baseline.py",
         "tests/test_report.py", "tests/test_round5.py",
         "tests/test_round3.py", "tests/test_v040.py", "tests/test_cli.py",
         "tests/test_round5_properties.py"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--only", default="",
                    help="comma-separated mutation numbers to run")
    ns = ap.parse_args()
    work = Path(tempfile.mkdtemp(prefix="modeldrift-mut-"))
    survivors = []
    try:
        wanted = {int(x) for x in ns.only.split(",") if x.strip()}
        for i, (fname, old, new, why) in enumerate(MUTATIONS, 1):
            if wanted and i not in wanted:
                continue
            tree = work / f"m{i}"
            shutil.copytree(ROOT, tree, ignore=shutil.ignore_patterns(
                ".git", "__pycache__", ".pytest_cache", ".ruff_cache",
                ".hypothesis"))
            target = tree / "modeldrift" / fname
            text = target.read_text(encoding="utf-8")
            if text.count(old) != 1:
                print(f"[{i}] SKIPPED (pattern found {text.count(old)}x): "
                      f"{why}")
                survivors.append((i, why, "pattern not found exactly once"))
                continue
            target.write_text(text.replace(old, new), encoding="utf-8")
            r = subprocess.run(
                [sys.executable, "-m", "pytest", "-x", "-q", "-p",
                 "no:cacheprovider", *TESTS], cwd=tree,
                capture_output=True, text=True)
            killed = r.returncode != 0
            print(f"[{i}] {'killed  ' if killed else 'SURVIVED'} {fname}: "
                  f"{why}", flush=True)
            if not killed:
                survivors.append((i, why, "tests still pass"))
            shutil.rmtree(tree, ignore_errors=True)
    finally:
        if not ns.keep:
            shutil.rmtree(work, ignore_errors=True)
    ran = len(wanted) if wanted else len(MUTATIONS)
    print(f"\n{ran - len(survivors)} of {ran} mutations caught")
    for i, why, note in survivors:
        print(f"  survivor [{i}] {why}: {note}")
    return 1 if survivors else 0


if __name__ == "__main__":
    sys.exit(main())
