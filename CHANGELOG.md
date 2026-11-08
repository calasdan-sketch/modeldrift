# Changelog

## 0.4.0 (unreleased)

Backward compatible: v0.3.0 baselines, run files, probe files, and the
probe-set hash are unchanged; every new flag is opt-in. Only exception,
stated plainly: similarity comparison of outputs between 5,000 and
20,000 characters now uses a word-level ratio instead of a character-level
one (verdicts for such long outputs can differ slightly; before, a single
pair took ~17 s). The only test edited is the version assertion.

### Added
- Confirmation resampling: `check --confirm-samples M --alpha A
  --confirm-scope changed|suspect`. Fresh-sample exact binomial test
  against the baseline's smoothed reproduction rate; sequential
  truncation (decision identical to the fixed-M test); new UNCONFIRMED
  verdict (excluded from the index); inconclusive stays CHANGED. Stored
  in the run file so `report` replays it.
- `baseline --baseline-samples N` (baseline-only sample count; hash unchanged).
- `--early-stop`: stop sampling a probe once a majority of its planned
  samples agree. Identical verdicts (property-tested), ~30% fewer calls.
- 95% Wilson interval on the drift index (text, JSON `index_ci95`, index file).
- `estimate` command, `--max-requests`, `--price-in/--price-out`, `usage:` line.
- `--retries` (429/502/503/504 only, Retry-After honoured, capped 30 s).
- Signals: provider-reported model string change, `finish_reason=length`,
  median answer-length shift. Never in the index.
- `benchmarks/simulate.py` + committed `benchmarks/results.json`.

### Security / robustness
- Never follow redirects (bearer key leak); 8 MiB response cap; refuse API
  key over cleartext http:// to non-loopback hosts (`--allow-insecure-http`).
- Escape control/bidi/zero-width characters and flatten newlines in
  everything untrusted before display.
- Deeply nested model JSON no longer crashes (RecursionError).
- Atomic writes; locked index read-modify-write.
- Long-output similarity ~1000x faster (word-level between 5k and 20k chars).

### Round 3 (still 0.4.0, unreleased)

Backward compatible: new flags are opt-in; two defaults changed on purpose -- `check` now appends to `./modeldrift-history.jsonl` (use `--no-history` to turn off; baseline does the same), and every text/JSON report gains a `by surface` line / `surfaces` field. Index entries gain `checks` and `max_index`.

#### Fixed
- A server dripping its response a byte at a time could hang a run forever (the socket timeout restarted on every byte; reproduced for body drip: 2 s timeout still hanging after 2 min). Each request is now abandoned after `--timeout` seconds total (headers and body).
- A clean re-check later in the same week overwrote an earlier alert in the weekly index. The latest `index` still wins, but `max_index` / `checks` keep the worst result and the audit history keeps every check.
- `--timeout 0` or negative is refused. Damaged index/history/baseline files shown by `index`, `history`, `status` give an error, not a traceback (fuzzed, 400 random corruptions, 0 crashes).
- Retry back-off can no longer sleep past `--deadline`.

#### Added
- `--deadline SECONDS` (probe/baseline/check): stop sending after a wall-clock budget; fails closed through the normal coverage rules.
- `history` command + `modeldrift-history.jsonl`: append-only, hash-chained record of every check (alert, ok, no-verdict) and baseline; `history --verify`; `check` refuses to append to a broken chain.
- `status` command (no request): baseline age, last check, chain state; `--max-check-age-days` exit-1 dead-man's switch; `--max-baseline-age-days` warning. `check --max-baseline-age-days` warns.
- `--format markdown|junit` for `check` and `report` (markdown puts untrusted text in code spans; JUnit is always well-formed XML).
- Per-surface counts (`json-2` -> `json`) in text and JSON reports.
- Index: change vs previous entry, `worst of N checks`, `index --csv` (formula-injection safe).
- tests/conftest.py runs every test in an empty temp directory (no stray files in the checkout).

#### Tests
- 160 -> 189 passing (29 new in tests/test_round3.py). Benchmark unchanged (no statistics code touched): see benchmarks/results.json.

### Tests
- 106 -> 160 passing (54 new in tests/test_v040.py; mock servers only).

### Round 5 (still 0.4.0, unreleased)

Backward compatible. Files written by v0.3.0 (baseline, run, index, probes)
still work -- pinned by a test using fixtures produced by the real v0.3.0 code.
Visible changes: `--version` now also names the author; JSON reports gain a
`tool` object; JUnit gains a `generator` property; `estimate` gains a
`resolution` note/field; `--format prometheus` is new.

- Author/maintainer is exactly "Calas Automations Inc." in pyproject
  (`authors`, `maintainers`), LICENSE, `__author__`, `--version`, JSON and
  JUnit tool metadata; a test pins every one. No GitHub URL in package metadata.
- Packaging: SPDX `license = "MIT"` + `license-files` (needs setuptools>=77 to
  BUILD; installing the wheel needs nothing), `py.typed` shipped, Python
  classifiers for the versions actually run (3.11-3.13).
- Fixed: a lone surrogate in a model answer (or any non-ASCII character on an
  ASCII/cp1252 console) crashed `check`/`report` with a traceback. The console
  now prints `\uXXXX` escapes instead of raising.
- Fixed: `safe_text` missed soft hyphen, the deprecated U+206A-206F controls,
  musical formatting characters, interlinear annotation marks, fillers,
  private-use and lone-surrogate code points; it now escapes every
  control/format/surrogate/private-use/line-separator category.
- Fixed: a probe/baseline/run/index file with invalid UTF-8 or absurd nesting
  gave a traceback; now a plain error. A UTF-8 BOM (Windows Notepad) is accepted.
- Fixed: the 95% interval could exclude its own estimate by one float ulp
  (k = n gave upper bound 0.9999999999999999).
- Fixed: JUnit `<failure>` bodies lost their line breaks.
- Windows (static review only): atomic replace retries on PermissionError;
  history and temp files open in binary mode.
- New: `--format prometheus` (text exposition format; never contacts anything).
- New: `benchmarks/mutation_check.py` (break one condition at a time, confirm
  the tests notice). It found an untested boundary (`p <= alpha`), now tested.
- Tests: 189 -> see docs/ROUND5.md (property tests with hypothesis, golden
  files for every output format, v0.3.0 upgrade fixtures).
