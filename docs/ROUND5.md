# Round 5 -- specialists, findings, ideas

Method, stated plainly: no sub-agent tool was available in this run, so one
author played each specialist in turn and ran real commands for each; every
finding names the command that showed it. Everything is mock-only: a local
fake HTTP server, no paid model call, no network use beyond read-only
`pip index versions` / `npm view` lookups. Windows and macOS were never run.

## Author line

`Calas Automations Inc.` (name only; no email, no GitHub handle, no GitHub URL
in the package metadata, because the repo is private). Round 4's tree already
used the company name; round 5 re-grepped the whole tree
(`grep -rniE "calasdan|dan calas|github\.com" .`: only third-party competitor
links in the README remain) and added what was missing: `__author__`,
`maintainers` in pyproject, the `--version` text, a `tool` object in JSON
reports, a `generator` property in JUnit, and tests that pin each of them.
Proof from the built artifacts:

```
unzip -p dist/modeldrift-0.4.0-py3-none-any.whl '*/METADATA' | grep -E '^(Author|Maintainer|License)'
Author: Calas Automations Inc.
Maintainer: Calas Automations Inc.
License-Expression: MIT
tar xzf dist/modeldrift-0.4.0.tar.gz -O --wildcards '*/PKG-INFO'   # same three lines
modeldrift --version   ->  modeldrift 0.4.0 (c) 2026 Calas Automations Inc., MIT License
```

## Specialists and findings

| Specialist | Finding | Command that showed it | Result |
|---|---|---|---|
| LLM evaluation / regression researcher | A probe set of 11 can only move the index in 9.09 steps and "nothing changed" still allows 25.9% true drift; users did not see this before spending money | `modeldrift estimate` (old output had cost only) | `estimate` now prints a resolution note and a `resolution` JSON field |
| LLM evaluation researcher | Model answers can contain lone surrogates or non-ASCII on a legacy console; the report crashed | `PYTHONIOENCODING=ascii modeldrift check ...` against a fake endpoint answering `"\ud800 中"` gave `UnicodeEncodeError` traceback | Fixed: console uses backslashreplace; test runs the CLI with ascii, cp1252 and utf-8 |
| MLOps engineer | No metrics format for a node_exporter textfile / Pushgateway | read `formats.py` | Added `--format prometheus` (+ example alert rules incl. a missing-check alert); parsed by an independent reference parser in the tests |
| MLOps engineer | JUnit `<failure>` body flattened all diff lines into one line | golden file review (`tests/golden/junit.xml`) | Fixed: one line per diff line, each still escaped |
| MLOps engineer | A baseline/run/index file saved by Windows Notepad (UTF-8 BOM) was rejected; invalid UTF-8 or 200,000 nested `[` gave a traceback | `printf '\xef\xbb\xbf...' > p.json; modeldrift probe --probes p.json`; `python3 -c "print('['*100000)" > n.json` | Fixed in all four readers via `fsio.load_json`; plain errors, exit 2 |
| MLOps engineer | Upgrade path: do v0.3.0 files still work? | built v0.3.0 from `git archive a55a3d6`, ran its `baseline` and `check` against a fake endpoint, then ran the new `report`, `index`, `check`, `status`, `history` on those files | Works; fixtures of the real v0.3.0 output are committed and a test replays them. (No published version exists to download: `pip download modeldrift==0.3.0` finds none.) |
| Statistician | The Wilson interval for k = n came out 0.9999999999999999, i.e. excluded its own estimate (and similar at k = 0) | hypothesis property `0 <= lo <= k/n <= hi <= 1` | Fixed (clamped around the estimate); test |
| Statistician | `binom_cdf` is a float sum; is it right? | differential test against exact rational arithmetic over n <= 60, p in 0.01..0.99 | Agrees to 1e-12 |
| Statistician | Multiple testing: confirmation tests each changed probe at level alpha, and the alert fires if ANY probe is confirmed, so the per-check false-alarm rate is above alpha when several probes look changed | reading `confirm.py`; the committed benchmark (simulated noise, no real drift) measures the realised rate: with a 9-sample baseline (`confirm+b9`) 0.0% to 2.0% false alerts across noise levels 0.02-0.10, plain `confirm` 0.5% to 24.2%, versus 1.4% to 46.6% for the v0.3 default | NOT changed (it would change alert semantics); recorded as idea 18 and in the limits |
| QA / test methodology | Mutation check: flip 14 key conditions one at a time, run the suite | `python benchmarks/mutation_check.py` | First run: 12 of 14 caught; the two survivors were real gaps (`p <= alpha` boundary; history `seq` check against a re-hashed forged record), both now tested. Second full run: 12 of 14; one survivor was an equivalent mutation (the Wilson LOWER clamp never matters; the mutation was retargeted to the upper bound, where `k == n` fails by one ulp for n = 4, 10, 14, ... and an exhaustive test now covers it) and one pattern had gone stale after a mypy edit. Final: those two re-run with `--only 5,13` and caught, so all 14 are caught (across two runs, not one clean full run) |
| QA / test methodology | Property tests: safe_text output is always encodable, clean and idempotent; JUnit always parses; Prometheus labels always parse; any single-byte change to the history file breaks verification | `pytest tests/test_round5_properties.py` | All hold (hypothesis, derandomized) |
| QA / test methodology | Golden files for every output format (text, JSON, Markdown, JUnit, Prometheus) with hostile text in them | `pytest tests/test_round5.py -k golden` | Added; regenerate with `MODELDRIFT_UPDATE_GOLDEN=1` and review the diff |
| Hostile-input fuzzer | Invisible characters not caught: soft hyphen, U+206A-206F, U+FFF9-FFFC, musical formatting marks, hangul/halfwidth fillers, private use, lone surrogates | `python3 -c "from modeldrift.textsafe import safe_text; ..."` | Fixed: every control/format/surrogate/private-use/line-separator character is escaped |
| Hostile-input fuzzer | Hostile `--model` string with an OSC title escape and a bidi override | `inj.py` run through text, markdown, junit, prometheus and json | No raw control character reached any output |
| Windows reviewer (static) | `os.replace` fails while another program holds the file; history file opened in text mode (CRT turns `\n` into `\r\n`) | reading `fsio.py` and `history.py` | Fixed by retry (Windows only) and `O_BINARY`; logic tested on Linux with a simulated PermissionError; NOT run on Windows |
| Technical writer | README said to install from a personal path and gave no author, no test requirements | read README | Fixed |
| Claude-Code / CI user | No example of a scheduled check or a CI summary | read `examples/` | Added `examples/github-workflow.yml` and `examples/prometheus-rules.yml` (examples; not run) |
| Competitor maintainer (read-only) | Re-checked the two strongest named in the README: promptfoo npm 0.125.1 (modified 2026-10-25, unchanged since round 3), Evidently 0.7.23 and DeepEval 4.3.3 on PyPI (unchanged). | `npm view promptfoo version time.modified`; `pip index versions evidently`, `... deepeval` | I read version lists only, not features; any claim about what they can do beyond the README's table is **unverified** |

## Scored ideas (value / differentiation / effort / risk, 1 = low, 5 = high)

| # | Idea | Value | Diff. | Effort | Risk | Status |
|---|---|---|---|---|---|---|
| 1 | Pin the author string in every shipped file and in a test | 4 | 1 | 1 | 1 | DONE |
| 2 | Prometheus text-format output | 4 | 4 | 2 | 1 | DONE |
| 3 | Resolution/power note in `estimate` | 4 | 4 | 1 | 1 | DONE |
| 4 | Console never raises on unprintable text | 5 | 1 | 1 | 1 | DONE |
| 5 | Escape the full set of invisible/format code points | 4 | 2 | 1 | 1 | DONE |
| 6 | Plain errors for bad UTF-8, deep nesting; accept BOM | 4 | 1 | 1 | 1 | DONE |
| 7 | Wilson interval contains its estimate | 2 | 1 | 1 | 1 | DONE |
| 8 | JUnit failure body keeps lines | 2 | 1 | 1 | 1 | DONE |
| 9 | Windows: replace retry, binary mode | 3 | 1 | 1 | 2 | DONE (static only) |
| 10 | Golden files for all five formats | 4 | 1 | 2 | 1 | DONE |
| 11 | Property-based tests (hypothesis) | 4 | 1 | 2 | 1 | DONE |
| 12 | Mutation sanity script | 4 | 2 | 2 | 1 | DONE |
| 13 | v0.3.0 upgrade fixtures + test | 4 | 1 | 2 | 1 | DONE |
| 14 | Example GitHub Actions workflow | 3 | 2 | 1 | 1 | DONE (not run) |
| 15 | Example Prometheus alert rules incl. dead-man's switch | 3 | 3 | 1 | 1 | DONE (not run) |
| 16 | sdist that can run its own tests (MANIFEST.in) | 3 | 1 | 1 | 1 | DONE |
| 17 | `py.typed` + a clean mypy run | 3 | 1 | 2 | 1 | DONE |
| 18 | Family-wise error control (Holm) across confirmed probes, behind a flag | 4 | 5 | 4 | 3 | NOT-DONE (changes alert semantics; needs a benchmark study first) |
| 19 | Alert debounce (`--alert-after N` consecutive checks) | 3 | 2 | 2 | 4 | NOT-DONE (can hide a real alert; fails open) |
| 20 | SARIF output | 1 | 1 | 2 | 1 | NOT-DONE (SARIF describes code locations; there is none) |
| 21 | Push to a Pushgateway/webhook | 3 | 1 | 3 | 3 | NOT-DONE (network sending; out of scope for a $0 local tool) |
| 22 | Mann-Kendall trend test over history | 2 | 2 | 3 | 2 | NOT-DONE (a fixed baseline already catches cumulative drift) |
| 23 | Sequential probability ratio test per probe | 3 | 4 | 5 | 3 | NOT-DONE |
| 24 | LLM-as-judge scoring for open-ended probes | 3 | 3 | 4 | 4 | NOT-DONE (needs paid calls; against the $0 rule) |
| 25 | Claude Code hook / MCP wrapper | 3 | 3 | 3 | 2 | NOT-DONE |
| 26 | Real Windows/macOS CI run | 4 | 1 | 3 | 1 | NOT-DONE (cannot run here) |
| 27 | Probe-set migration tool between probe-set versions | 2 | 2 | 3 | 2 | NOT-DONE |
| 28 | Pass a provider `seed` parameter | 3 | 2 | 2 | 3 | NOT-DONE (support varies by provider; unverified) |
| 29 | `history --csv` export | 2 | 1 | 1 | 1 | NOT-DONE |
| 30 | Drop 3.9 from `requires-python` until it is run | 2 | 1 | 1 | 2 | NOT-DONE (syntax-checked for 3.9; Dan's call) |

## Numbers

- Tests: 189 before, 245 after (Python 3.13; 74 s before, about 75-80 s after on a loaded machine).
- Benchmark (`python benchmarks/simulate.py --trials 1000 --seed 7`): output is
  byte-identical to the committed `benchmarks/results.json` (no verdict logic
  changed). It took about 21 minutes on a heavily loaded shared machine.
- Lint: `ruff --select E9,F` clean on the package; mypy 2.4.1 (`--python-version 3.10`,
  `--ignore-missing-imports`): 12 errors before, 0 after. Type checks and lint are not
  configured in the project; the commands are in this file.

## What I could not test

- Windows and macOS (never run). Python 3.9 and 3.10 (only a syntax check with
  `ast.parse(feature_version=(3, 9))`).
- Prometheus, JUnit and Markdown outputs against real consumers; the example
  workflow and alert rules were not run.
- Any real provider. All verdicts come from a fake server.
- Competitor features beyond version lists.
- Fresh-clone install of the sdist from a package index (nothing is published).
