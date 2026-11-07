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

### Tests
- 106 -> 160 passing (54 new in tests/test_v040.py; mock servers only).
