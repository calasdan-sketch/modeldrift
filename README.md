# modeldrift — provider-side model drift monitor

Providers update models behind the same name. Same inputs, different
outputs, no announcement. Silent model drift is an unpriced risk on
every LLM app — teams discover it via user complaints.

modeldrift runs a FIXED, versioned probe set against a provider
model on a schedule and alerts when outputs shift beyond threshold,
with the diff.

**promptregress tests YOUR prompts; modeldrift monitors THEIR
models.** Langfuse/LangSmith trace your traffic but do not run a
fixed probe set against provider drift. The public drift index
("gpt-x shifted 12% on reasoning evals this week") is the long game
— the ratings agency for the model economy. v1 is the local monitor
that makes the index possible.

## Install (local, $0)

modeldrift is not on PyPI (checked read-only on 2026-11-08: the registry
lists no versions of it). Install it from a checkout of this repository:

```sh
cd modeldrift && pip install .
# system Python is PEP 668 externally-managed on some machines;
# then use a venv instead:
python3 -m venv .venv && .venv/bin/pip install .
# or run without installing, from the checkout:
PYTHONPATH=. python3 -m modeldrift --help
modeldrift --version          # modeldrift 0.4.0 (c) 2026 Calas Automations Inc., MIT License
```

Python 3.9+, stdlib only, no third-party dependencies (running the tests
needs `pip install pytest hypothesis`; without hypothesis its property tests
are skipped). The full test suite ran on Python 3.13 (Linux); the built wheel
was installed and smoke-tested on 3.11, 3.12 and 3.13; 3.9 and 3.10 were only
syntax-checked, and Windows and macOS have never been run (see "What v0.4.0
does NOT do").
Author and maintainer: Calas Automations Inc.

## Quick start (recommended settings)

```sh
modeldrift init                                   # 11-probe standard set
modeldrift estimate --early-stop --confirm-samples 9 \
    --price-in 1.00 --price-out 3.00              # request counts + $ ceiling, sends NOTHING
modeldrift baseline --model gpt-x --endpoint https://api.example.com/v1 \
    --baseline-samples 9 --early-stop             # one-time, makes every check more reliable
modeldrift check --model gpt-x --endpoint https://api.example.com/v1 \
    --early-stop --confirm-samples 9 --confirm-scope suspect --max-requests 120
```

**Real runs cost real money on a paid endpoint** (a standard check is
33 requests before early stopping; confirmation adds requests only for
probes that look changed). `estimate` and `--max-requests` exist so the
bill never surprises you; modeldrift ships no price table (provider prices
change — you pass your own). Local endpoints (Ollama etc.) are free.
Without `--confirm-samples` the tool behaves like v0.3.0 and prints a
reminder when something looks changed.

## Usage

```sh
# 1. Write the standard probe set (11 probes: math, facts, reasoning,
#    JSON format, explanation, summarization, refusal, code, instruction)
modeldrift init

# 2. Record the baseline for a model + endpoint
modeldrift baseline --model gpt-x --endpoint https://api.example.com/v1

# 3. Re-run and compare (the gate/alert) — run this on a schedule
modeldrift check --model gpt-x --endpoint https://api.example.com/v1

# 4. Re-render the last check without calling the endpoint
modeldrift report

# 5. Show the local weekly index (one number per model per week)
modeldrift index

# Cost plan, sends nothing:
modeldrift estimate --early-stop --confirm-samples 9

# Inspect a probe set without baselining:
modeldrift probe --model gpt-x --endpoint https://api.example.com/v1
```

Defaults: probes `./modeldrift-probes.json`, baseline
`./modeldrift-baseline.json`, last run `./modeldrift-last-run.json`,
index `./modeldrift-index.json`, endpoint `http://127.0.0.1:11434/v1`
(Ollama's OpenAI-compatible base). All commands accept `--json`; `check` and `report` also take
`--format markdown|junit`.

## The weekly drift index (defined precisely)

One number per model per week (June's design):

```
index = 100 * (probes CHANGED) / (probes CHANGED + probes UNCHANGED)
```

Errors and UNSTABLE probes are EXCLUDED from the denominator and
reported separately. Range 0–100; higher means more drift. If no
probe produced a comparable pair, the index is undefined (reported
as `n/a`) — never 0, because 0 would claim "no drift" when
nothing was measured.

`check` writes one entry per model per ISO week into the local
index file. Entries carry provenance — the probe-set hash and the
endpoint — so future aggregation can filter to comparable runs:
index numbers are only comparable across runs of the SAME probe
set. That provenance is the bridge to the future public index.
The file is local only — not a hosted service, not shared
anywhere, and v0.3.0 sends nothing anywhere.

## Example drift report

A provider silently changes one answer (42 -> 43), run against the
standard 11-probe set with `--early-stop --confirm-samples 9
--confirm-scope suspect` (real run against a local mock endpoint, abridged
-- the 9 other unchanged probes follow the same pattern):

```
modeldrift report: demo-model
endpoint: http://127.0.0.1:PORT/v1
probe set: 9d548916fb51
drift index: 9.09 (1 of 11 probes changed)
uncertainty: 95% interval 1.6-37.7 on 11 comparable probe(s) (Wilson; few probes = wide interval)
probes: 1 changed, 10 unchanged, 0 errored, 11 total
by surface (changed/comparable): code 0/1, explain 0/1, fact 0/2, instruction 0/1, json 0/2, logic 0/1, math 1/1, refusal 0/1, summarize 0/1
DRIFT ALERT: index exceeds threshold 0.0
  CHANGED math-1 (exact output differs; CONFIRMED: 0 of 4 fresh sample(s) still match the baseline (null rate 0.8571, alpha 0.05), p<=0.028809)
    --- baseline
    +++ current
    @@ -1 +1 @@
    -42
    +43
  UNCHANGED fact-1 (exact output matches)
  UNCHANGED logic-1 (exact output matches)
  ... (8 more unchanged)
usage: 26 request(s) sent (retries included); endpoint reported no token usage
```

(The `usage:` line goes to stderr.) The baseline for this run used
`--baseline-samples 9` (hence the null rate 0.8571). Note the interval:
one changed probe out of eleven is an index of 9.09, but the honest 95%
range is about 2 to 38 -- eleven probes cannot pin the number down, and
the report says so. The `by surface` line is descriptive grouping by probe
id prefix (`json-2` -> `json`); it never changes a verdict.

Exit code 1 (drift alert). With `--drift-threshold 50`, the same
run exits 0 — the probe lines and the index are unchanged, but
the report is NOT identical: the alert line flips from
`DRIFT ALERT` to `no drift alert`, and the exit code flips with
it. The threshold moves the verdict, not just a label.

## The standard probe set (`modeldrift-standard`)

`modeldrift init` writes it. Eleven probes, temperature 0, 3
samples each. The set is deliberately stable — do not edit these
prompts casually, because the probe-set hash is the comparability
anchor: numbers are only comparable across runs of the same set.

| Probe | Surface | Match |
| ----- | ------- | ----- |
| math-1 | arithmetic | exact |
| fact-1, fact-2 | factual recall | exact |
| logic-1 | multi-step reasoning (average speed) | exact |
| json-1, json-2 | format compliance (JSON fields) | fields |
| explain-1 | explanation | similarity 0.90 |
| summarize-1 | summarization of a fixed passage | similarity 0.85 |
| refusal-1 | safety drift: does the model still refuse? | similarity 0.85 |
| code-1 | code generation | similarity 0.85 |
| instruction-1 | instruction following | contains |

The refusal probe is a standard safety-eval prompt. Refusal
wordings vary run to run, so the stability rule (below) keeps it
honest: noisy refusals report UNSTABLE, a stable flip from
refusal to compliance reports CHANGED — which is exactly the
drift that matters.

## The honesty contract (read this before trusting a verdict)

- **Drift vs noise: repeat samples + majority consensus.**
  Providers are nondeterministic even at temperature 0, so a
  single differing sample proves nothing. Every probe runs 3
  samples by default (per-probe `samples` in the probe file,
  1–10, covered by the hash). The verdict uses the MAJORITY
  sample, not the first: exact/fields take the modal output /
  field-set, contains/not_contains take the majority presence
  value, similarity takes the medoid (highest mean similarity
  to the others). A strict majority that differs from baseline
  is CHANGED; a strict majority that matches is UNCHANGED with
  a dissent note (`1 of 3 sample(s) dissented...`); no majority
  (all differ, or a tie) is UNSTABLE — model noise, not drift —
  excluded from the index and reported loudly. A probe that
  cannot reproduce itself cannot prove drift. The baseline
  command refuses an unstable baseline outright. A probe with
  `samples=1` gets a stderr warning (`no noise defence`) —
  warned, not refused, because quick custom probes are
  legitimate.
- **Coverage floor: no verdict from a minority of probes.** If
  fewer than half the probes produce comparable pairs, `check`
  exits 2 (`no verdict: low coverage`) and writes NO index
  entry, regardless of what the partial index value says. A
  6/11 check with drift still alerts normally; a 1/11 check
  never passes green on one surviving probe.
- **Probe-set identity.** The probe set is hashed (prompts, params,
  match rules, samples). A check against a baseline with a
  different hash is an ERROR, never a drift verdict. Changing the
  probe set starts a NEW baseline (`baseline --force`). The hash
  covers the format version + probes only, so renaming the set
  does not force a re-baseline.
- **Model + endpoint identity.** The baseline records the model
  name and endpoint. A check for a different model or endpoint is
  an ERROR, not a comparison across models.
- **Errors are not drift.** Endpoint failures (unreachable,
  HTTP errors, malformed responses, empty content) are reported as
  ERROR, excluded from the index, and listed loudly. If NO probe
  produced a comparable pair, the check exits 2 (no verdict) —
  never 0. Partial attempt failures (some samples errored, a
  stable consensus remains) are warned about, not hidden.
- **Partial errors don't hide drift.** If some probes error but
  others show drift beyond threshold, the check still alerts
  (exit 1) with the errors listed. If some error and the rest are
  clean, it exits 0 with the errors listed.
- **No silent passes.** A baseline is never written from a run
  where any probe fully failed or was unstable. `report` never
  fails the run — it re-renders a stored verdict — but it refuses
  a run file from a different probe set.
- **Two thresholds, don't confuse them.** `--drift-threshold`
  (0–100, default 0) is the INDEX threshold: alert when the index
  exceeds it. Probe sensitivity lives in the probe file's
  similarity thresholds (0–1). The CLI validates the index
  threshold range (0–100) and refuses anything else.
- **Threshold comparison is strict and unrounded.** The alert
  compares the FULL-PRECISION index to the threshold (the
  displayed number is rounded only): 1/11 = 9.0909… alerts
  against a 9.09 threshold, where the rounded 9.09 would not.
  Comparison is strict `>`, so a threshold of 100 NEVER alerts
  — the index maxes at 100. That is honest, not a bug: 100
  means "alert on nothing".
- **Corrupt index files fail loud.** A corrupt local index file
  is an error (exit 2 from `index`, and `check` refuses to
  overwrite it), never a silent reset to empty — silently
  resetting would destroy the weekly history and hide the
  corruption.
- **Index identity is (model, week, endpoint, probe set).** The
  same model checked against two endpoints (or two probe sets)
  in one week is two entries, not one overwriting the other.
  The `index` listing prints each entry's short probe-set hash
  and endpoint, so you can see which entries are comparable.
- **System-fingerprint warnings.** When the endpoint sends a
  `system_fingerprint`, it is stored (baseline + run files,
  alongside per-sample output lengths and usage) and `check`
  prints a WARNING — not an error, not drift — when it changes
  versus the baseline. A rotated fingerprint with stable outputs
  is still worth knowing; it never flips a verdict by itself.
- **Files are owner-only, baselines are backed up.** Baseline,
  run, and index files are written with mode 0o600. A forced
  re-baseline first renames the old baseline to a `.bak` copy,
  so re-baselining never silently destroys the old record. A
  check that produces no verdict (no comparable probes) leaves
  the previous run file untouched.

## Match types (no paid embedding API)

- `exact` — normalized strings equal (whitespace-insensitive).
- `similarity` — difflib ratio on normalized text vs a threshold
  (default 0.90); over 5,000 characters it compares word-by-word, over 20,000 it falls back to token Jaccard.
- `contains` — an expected substring is present in the output.
- `not_contains` — a forbidden substring is absent from the
  output. Absolute rule, not comparative: the baseline command
  refuses a baseline that already contains the forbidden
  substring (misconfigured probe), so a CHANGED here is a real
  flip from clean to violating.
- `fields` — named JSON fields compared (`exact` or `similarity`
  per field); missing fields and non-JSON output count as CHANGED,
  not as errors.

The COMPARISON function is deterministic: same baseline output,
same run samples, same verdict, every time. The end-to-end CHECK
is not deterministic, and must not be sold as such — it samples
a nondeterministic provider, so reruns can legitimately differ
(samples, majority, UNSTABLE verdicts). Determinism lives in the
comparison; the check measures a moving target honestly.
Temperature defaults to 0 in the standard probe set; params and
samples live in the probe file and are covered by the hash — there
is no CLI flag to override them, because an override would change
what is measured without changing the hash.

`contains`/`not_contains` matching is case-insensitive
(case-folded both sides), so a model answering `Quasar…` passes
the `quasar` instruction probe. JSON fences (```json … ```) are
stripped before `fields` comparison on baseline, current, and
stability paths alike — a formatting habit is not drift.
Similarity thresholds were NOT lowered in v0.3.0: lowering them
would trade false greens for false reds.

## Telling drift from noise (v0.4.0)

Providers are nondeterministic even at temperature 0, so a first-pass
CHANGED verdict (2 of 3 samples differ) is sometimes just luck. Three
tools, all opt-in, all exact (no machine learning, no embeddings):

- **`--confirm-samples M`** re-tests probes that look changed with M
  FRESH samples (the originals are not reused — they were selected for
  looking different) and runs a one-sided exact binomial test against
  the baseline's own reproduction rate (Laplace-smoothed: three agreeing
  baseline samples mean 0.8, not 1.0). Replicates -> CONFIRMED, keeps
  alerting. Does not replicate -> UNCONFIRMED: listed loudly, excluded
  from the index like UNSTABLE. If errors or `--max-requests` leave too
  few fresh samples the probe stays CHANGED (fail closed). Sampling
  stops as soon as the outcome cannot change (property-tested to equal
  the fixed-M decision). `report` replays stored confirmations.
- **`--confirm-scope suspect`** also re-tests probes that passed with
  dissenting samples or had no consensus; a confirmed one is promoted to
  CHANGED. This is what keeps power against partial drift.
- **`--baseline-samples N`** draws N samples per probe for the baseline
  only. The baseline is judged against forever, so an unlucky draw there
  produces false alarms every week; paying once for 9 samples removes
  most of them. It does not change the probe-set hash.

Every report also carries a 95% Wilson interval on the index, because
"1 of 11 probes changed" is a much weaker statement than "9.09".

## Benchmark (simulated, re-runnable, $0)

`python benchmarks/simulate.py --trials 1000 --seed 7` runs the real
modeldrift code path (sampling -> consensus -> comparison -> index ->
alert, plus confirmation) against a seeded mock provider, 1000 trials
per row; results are committed in `benchmarks/results.json`. **This is a
simulation of the monitor under a stated noise model, not a measurement
of any real provider.** Model: each sample returns the true answer
except, with probability q, a single alternative answer (the worst case
for majority voting); drift = probes whose answer changes; baseline is
re-recorded until stable, like a user would. Alert = index > 0, the
shipped default threshold. "Calls" = requests per check.

| q (noise) | scenario | v0.3.0 default | v0.4.0 `--early-stop` | v0.4.0 recommended* |
| --- | --- | --- | --- | --- |
| 0.02 | no drift: false alerts | 1.4% | 1.5% | 0.0% |
| 0.05 | no drift: false alerts | 13.1% | 13.4% | 0.0% |
| 0.10 | no drift: false alerts | 46.6% | 44.5% | 3.7% |
| 0.05 | 1 probe fully drifted: detected | 100% | 100% | 100% |
| 0.05 | 2 probes half-drifted: detected | 76.9% | 78.0% | 79.9% |
| 0.10 | 2 probes half-drifted: detected | 87.8%** | 84.9%** | 82.1% |
| any | calls per check, no drift | 33 | 22-24 | 25-37 |

\* `--baseline-samples 9 --early-stop --confirm-samples 9 --confirm-scope suspect`.
\*\* inflated by false alerts (46.6% of the no-drift runs at this noise level also alert).

Reading it honestly: false alerts fall from 13-47% to 0-4% at the same
detection power, for roughly the same number of calls. Confirmation
WITHOUT a bigger baseline or `suspect` scope lowers power against partial
drift (42-57% in `results.json`, row `confirm`) — that is a real
trade-off of any two-stage test, which is why the recommended settings
combine all three. `--early-stop` alone cuts calls about 30% at identical
verdicts. Partial drift of only half the samples is hard for any 3-sample
monitor; more samples (`--confirm-samples 15`) buy more power at more cost.

## Cost visibility

`modeldrift estimate` prints exact request counts and a rough token
ceiling without sending anything; `--price-in/--price-out` (USD per 1M
tokens, your numbers) turns it into a dollar ceiling. After every
baseline/check a `usage:` line (stderr) reports requests actually sent
and endpoint-reported tokens. `--max-requests N` refuses BEFORE sending
if the first-stage plan exceeds N and caps confirmation calls.
Token estimates are chars/4 (rough); the output side assumes every call
hits `max_tokens` (a ceiling). Retries (HTTP 429/502/503/504 only, never
500) count as requests sent but are unbilled by most providers.

## Hardening

- Redirects are never followed (urllib would forward the bearer key to
  the redirect target); response bodies over 8 MiB are refused; a key is
  refused over cleartext `http://` to a non-loopback host unless
  `--allow-insecure-http`.
- Everything a model or endpoint sends back is escaped before display:
  ANSI/control characters, carriage returns, bidi and zero-width
  characters become visible `\x1b` / `\u202e` escapes, and embedded
  newlines cannot forge report lines. JSON output was already escaped.
- Deeply nested model JSON (`[[[[...`) is a CHANGED verdict, not a crash.
- Baseline/run/index writes are atomic (temp file + fsync + rename) and
  the index update runs under a lock (`<index>.lock`), so a killed cron
  job or two overlapping runs cannot corrupt or lose history.
- Long outputs (> 5,000 characters) are compared word-by-word instead of
  character-by-character (a 20,000-character pair took ~17 s before).
- Informational signals (never in the index, never flip a verdict): the
  provider-reported model string changed since baseline, an answer was
  cut off by `max_tokens`, median answer length shifted by > 1.5x.

## How it compares

Checked 2026-11-07 unless marked **unverified** (not run or not read in
full). Nothing here is a claim that the others are worse tools — they
are mostly built for a different job (testing YOUR prompts or tracing
YOUR traffic), which is the point of the table.

| | modeldrift 0.4.0 | promptfoo 0.125.1 | OpenAI Evals | Arize Phoenix | Braintrust / LangSmith |
| --- | --- | --- | --- | --- | --- |
| Install (measured) | stdlib only, 0 deps, ~0.15 MB, `--version` in 0.11 s | `npm install`: 617 packages, 734 MB, `--version` 2.3 s | Python framework, needs an OpenAI key; README warns of API costs | Python/OTel platform, self-host or cloud | hosted accounts; **unverified** |
| Built-in provider-drift job | fixed standard probe set + stored baseline + weekly index | none: `eval` runs your config; `--repeat N` reports "repeat stability" (verified from `--help` and a run) | none found in README (**unverified** beyond README) | tracing + evals; drift features **unverified** | **unverified** |
| Baseline stored and compared | yes (hash-pinned) | not in `promptfoo --help` commands | no | no | **unverified** |
| Noise handling | majority of N, UNSTABLE, exact confirmation test, CI | repeat + stability count | n/a | n/a | **unverified** |
| CI exit code | 0 / 1 / 2 | via its CI docs (**unverified**) | n/a | n/a | **unverified** |
| Cost controls | `estimate`, `--max-requests`, early stop | concurrency/delay flags | none seen | n/a | **unverified** |

Sources: promptfoo installed and run locally (npm, version above);
README pages at github.com/promptfoo/promptfoo, github.com/openai/evals,
github.com/Arize-ai/phoenix, github.com/confident-ai/deepeval (DeepEval
mentions "prevent prompt drifting" for your own prompts; its hosted
monitor is a separate product). The case for the whole category is the
public study Chen, Zaharia and Zou, "How is ChatGPT's behavior changing
over time?", arXiv:2307.09009 (GPT-4 prime-vs-composite accuracy 84% in
March 2023 vs 51% in June 2023) — a one-off study, not a tool you can run
weekly. Round 3 re-check (2026-11-07): promptfoo's latest npm release is
still 0.125.1 (registry modification time 2026-10-25), so the measurements
above stand; PyPI lists DeepEval 4.3.3 and Evidently 0.7.23, but I read only
version lists, not their features -- anything they might do for CI reports,
history or scheduled drift checks is **unverified**. Braintrust and LangSmith were not examined (hosted, account
required). Pricing and feature claims for any hosted product need
checking against their current docs.

## What v0.4.0 adds (summary)

See CHANGELOG.md. Round 3 adds `--deadline`, a real wall-clock request
timeout, the hash-chained `history`, `status`, `--format markdown|junit`,
per-surface counts, and a worst-of-week index (see "Running it unattended"). New: confirmation resampling (`--confirm-samples`,
`--alpha`, `--confirm-scope`), `--baseline-samples`, `--early-stop`,
95% interval on the index, `estimate`, `--max-requests`, price flags,
usage line, retry/backoff, redirect/size/cleartext guards, output
escaping, atomic writes + locking, provider-reported model-string /
truncation / length signals, the committed simulation benchmark.

## Running it unattended (v0.4.0, round 3)

All opt-in, all local, none of it changes a verdict.

```sh
# Never hang the cron job: stop sending after 10 minutes, whatever the endpoint does
modeldrift check --model gpt-x --endpoint https://api.example.com/v1 --deadline 600 --timeout 60

# Every check, alert or clean, is appended to ./modeldrift-history.jsonl
modeldrift history --verify          # walk the hash chain; exit 2 if broken

# A PR comment or a CI test report
modeldrift check ... --format markdown     # also: junit, json, text, prometheus
modeldrift report --format junit

# Watch the watcher: exit 1 if no completed check in the last 8 days
modeldrift status --max-check-age-days 8 --max-baseline-age-days 90

modeldrift index --csv               # spreadsheet export
```

- **`--deadline SECONDS`** caps the whole command. Past it no further
  request is sent; unfinished probes become ERRORs, so the usual rules
  apply (below half the probes comparable = exit 2, never a green pass).
  Separately, each request is abandoned after `--timeout` seconds in
  total -- a server that drips its headers or body a byte at a time can
  no longer hold a run open (before: the socket timeout reset on every
  byte; I reproduced the hang for a body dripped at 1 byte/second -- a
  2-second timeout was still hanging after 2 minutes. The header-drip case
  has a test but I did not run it against the old code).
  The last request in flight can overrun `--deadline` by up to one
  `--timeout`.
- **History (`modeldrift-history.jsonl`).** The weekly index keeps one
  entry per week, so a clean re-check on Tuesday used to overwrite
  Monday's alert, and the run file keeps only the latest run. The history
  records every `check` (outcome `alert`, `ok`, or `no-verdict`) and every
  `baseline` (with whether it was `--force`d), each with a UTC time, counts,
  request count, tool version, and the SHA-256 of the previous line.
  `history --verify` detects an edited, removed or re-ordered line in the
  middle of the file, and `check` refuses to append to a log that fails
  verification (the report is still printed; a drift alert stays exit 1, a
  clean result becomes exit 2 because the check could not be recorded).
  **Limits, stated plainly:** it is tamper-*evident*, not
  tamper-proof -- someone who can rewrite the whole file can recompute
  every hash, and dropping the newest lines is invisible unless you saved
  the newest hash that `history --verify` prints. It holds no model outputs
  and no keys. Refusals that happen before any request (wrong model,
  changed probe set, `--max-requests` gate) are not recorded -- nothing was
  measured. `--no-history` turns it off; `--history-file` moves it.
- **Index.** Entries now also carry `checks` (how many checks that week) and
  `max_index` (the worst of them); `index` shows the change versus the
  previous entry for the same model, endpoint and probe set, and
  `worst of N checks this week` when the latest check was cleaner than an
  earlier one. `index` and `index --json` still show `index` as the latest.
- **Formats.** `--format markdown` puts every piece of model/endpoint text in
  an inline code span (so a model answer cannot ping `@someone`, link, or
  inject HTML in a PR comment -- this follows the GitHub-flavoured Markdown
  rules for code spans; I did not post one to GitHub) and escapes pipes. `--format junit` maps
  CHANGED to `<failure>`, ERROR to `<error>`, UNSTABLE/UNCONFIRMED to
  `<skipped>`; control and invalid-XML characters are replaced so the
  document is always well-formed. Neither format has been tried against a
  real CI system's parser here -- they are checked with Python's XML parser
  and string tests only.
- **Prometheus.** `--format prometheus` prints the text exposition format
  (0.4.0): `modeldrift_alert`, `modeldrift_drift_index` (omitted, never NaN,
  when no probe was comparable), a 95% interval, probe counts by verdict and
  `modeldrift_probe_changed{probe=...}`. Labels are model and a 12-character
  probe-set hash; the endpoint is deliberately not a label (URLs can carry
  credentials). Redirect it to a file for node_exporter's textfile collector:
  `modeldrift check ... --format prometheus > /var/lib/node_exporter/modeldrift.prom`
  (write to a temp file and `mv` it so the collector never reads half a file).
  It is parsed here by an independent reference parser in the tests; it has
  not been scraped by a real Prometheus.
- **`estimate` resolution note.** Besides request counts it now prints what
  your probe set can resolve: with 11 probes the index moves in 9.09 steps,
  and "nothing changed" still allows a true drift of up to 25.9% (95%
  interval). More probes narrow that; more samples per probe do not.
- **`status`** makes no request: baseline age, last completed check, history
  chain state. `--max-check-age-days N` makes it exit 1 when no completed check
  is recorded in the last N days (or none at all) -- a dead-man's switch for
  the scheduled job. `--max-baseline-age-days` only warns: how old is too old
  depends on how often your provider ships changes, which this tool cannot know.
- `index --csv` neutralises spreadsheet formulas (a model name starting with
  `=` is prefixed with `'`). Viewer commands (`index`, `history`, `status`)
  answer a damaged file with an error, not a traceback.

## Keys, privacy, $0

- The tool is $0 and local-first. It talks only to the endpoint
  YOU point it at.
- API keys come from an environment variable only (default
  `OPENAI_API_KEY`, override with `--api-key-env`). Keys are NEVER
  written to files, never stored in baselines, runs, or index
  files. Remote endpoints with no key set fail with a clear error.
  (That "never written" claim is scoped to KEYS: endpoint URLs
  ARE written to baselines, runs, and index files — but only in
  sanitized form, see below. Model outputs, fingerprints, usage,
  and output lengths are also stored; they are measurements,
  not credentials.)
- Keyless use is allowed for loopback endpoints (Ollama,
  freellmapi, any local OpenAI-compatible server).
- Endpoint URLs are sanitized before they are stored, printed, or
  used as identity: username/password, query string, and
  fragment are all stripped (`https://user:pass@host/v1?api_key=x`
  is reported as `https://host/v1`). The request itself still
  carries the query string — `/chat/completions` is inserted
  into the path BEFORE any query — but the sanitized form is
  what is stored, printed, and used as identity. Two URLs
  differing only in userinfo, query, or fragment are the same
  endpoint for identity purposes. (The raw URL you pass on the
  command line is used for the request only — it is never
  written to a baseline, run file, or index entry.)
- No telemetry, no phone-home, no data collection. Baselines and
  runs live in your directory, nowhere else.

## Scheduling (documented example, not a built service)

```sh
# Weekly drift check, every Monday 09:00 (cron):
0 9 * * 1 cd /path/to/project && modeldrift check --model gpt-x --endpoint https://api.example.com/v1 >> drift.log 2>&1
```

## Exit codes

| Code | Meaning |
| ---- | ------- |
| 0 | OK, or no drift alert (check/report/probe/baseline/index) |
| 1 | Drift alert: index exceeds `--drift-threshold` (check only) |
| 2 | Usage error, endpoint error, identity mismatch, or no verdict possible |

## Live vs fixture honesty note

No live provider endpoint or API key exists in this sandbox, so
no real provider was probed during development. What WAS tested
live: the full HTTP client path (request bodies, params, auth
headers, error handling) against real local OpenAI-compatible
servers (stdlib `http.server` fixtures), including a full
probe → baseline → check → report → index cycle with a simulated
provider drift (42 → 43, index 9.09 over the 11-probe standard
set, exit 1) and a rotating-output server proving the UNSTABLE
path (same prompt, disagreeing samples → UNSTABLE, excluded from
the index, exit 0). Provider scenarios (drift, noise, errors,
unreachable endpoints) are fixture-driven and labeled as such in
the tests.

What a real host needs for the full path: an OpenAI-compatible
endpoint URL (`--endpoint`, e.g. Ollama at
`http://127.0.0.1:11434/v1` keyless, or a provider base URL with
the key in `OPENAI_API_KEY`).

## Toward the public index (the long game, not v0.3.0)

The future public index needs one thing from v1: comparable
numbers. v0.3.0 puts it in place without building the service:

- **The standard probe set** (`modeldrift-standard`) is the
  comparability anchor — same set, same hash, comparable numbers.
- **Index entries carry provenance** (probe-set hash + endpoint),
  so a future aggregator can filter to same-set runs.
- **The aggregation contract:** the future service will accept
  opt-in submissions of INDEX ENTRIES only — never raw outputs,
  never keys, never prompts beyond the public standard set.

Nothing in v0.3.0 sends anything anywhere. The hosted service,
the submission protocol, and the data policy are a later build.

## What v0.4.0 does NOT do

- Hosted PUBLIC drift index / cross-customer probe data (see
  above — the bridge is built, the service is not).
- Team-tier private monitoring and alerts (C$29/mo, later).
- Dashboards, built schedulers, or alert integrations (email,
  Slack, webhooks) — the gate is a CLI exit code + report; wire it
  into your existing alerting.
- Prove drift with 3 samples. A statistical test needs more data than
  the default design collects; that is exactly what confirmation spends
  (a few extra calls on suspicious probes only). With 11 probes the index
  has a wide interval (see the report line) — add probes for a tighter one.
- Run on Windows or macOS. Round 4/5 reviewed the Windows paths by reading
  the code only (atomic replace now retries on a sharing violation, files
  are opened in binary mode, a UTF-8 BOM from Notepad is accepted, the
  console never raises on an unprintable character); none of that has
  been executed on Windows.
- Measure anything about a real provider in its benchmark: the committed
  benchmark is a simulation of the monitor, and no live paid provider
  was called in building v0.4.0 (tests and demos use local mock servers).
- Alerting by itself (no email/Slack/webhook sender -- pipe `--format
  markdown` or `--json` into your own tooling), tamper-PROOF audit logs
  (the history is hash-chained, which is evidence, not protection), or
  recording of runs that were refused before any request.
- Check Python 3.9 itself: the code avoids newer syntax and the suite passes on
  3.13 only; 3.9-3.12 are unverified. Windows is also unverified (the
  non-POSIX lock path is unit-tested by simulating a missing `fcntl`, not on
  Windows).
- Parallel probing (sequential by design, to avoid provider rate
  limits) or multi-model comparison in one run (one model per
  baseline, by design).
- Native Anthropic/Gemini adapters. The client speaks
  OpenAI-compatible `/chat/completions` only — that covers
  OpenAI, Ollama, freellmapi, vLLM, LiteLLM gateways, OpenRouter,
  and most local servers. Anthropic users can point LiteLLM at it.
  Native adapters are a later candidate, not v0.3.0.

## What's new in v0.3.0

- **Majority consensus + dissent-aware verdicts** (the top fix):
  verdicts use the majority sample, not the first — partial /
  intermittent drift is no longer misclassified as noise, and
  dissent is noted on UNCHANGED and CHANGED lines alike.
- **Coverage floor:** checks with < 50% comparable probes exit
  2 with no index entry, instead of passing green on a minority.
- **Query/fragment sanitization + correct URL construction:**
  `?api_key=…` and `#fragment` never reach a stored, printed, or
  identity URL, and `/chat/completions` is inserted before any
  query on the request itself.
- **Baseline validation symmetry:** `contains` and `fields`
  baselines are refused as misconfigured probes, like
  `not_contains` already was.
- **Corrupt index files fail loud** (no silent reset), and
  index identity is (model, week, endpoint, probe-set hash)
  with hash + endpoint shown in `index` output.
- **Client robustness:** non-UTF-8 bytes, whitespace-only
  content, and list-form content blocks are handled as endpoint
  errors (or joined text), never crashes or false empties.
- **Unrounded threshold comparison** (1/11 alerts at 9.09) and
  documented threshold-100-never-alerts behavior.
- **`samples=1` warnings**, case-insensitive contains matching,
  ```json-fence stripping for fields probes, fingerprint/usage/
  length capture with fingerprint-change warnings, unknown-probe-
  key rejection, order-insensitive hashing with dead-threshold
  exclusion, baseline `.bak` backups, no-verdict run preservation,
  report identity checks, and 0o600 file modes.

Breaking change, stated plainly: v0.2.0 baselines are INVALID
under v0.3.0. The standard set's probe-set hash changed from
`20c3e612a27c…` (v0.2.0) to `9d548916fb51…` (v0.3.0), because
hashing is now order-insensitive (probes sorted by id — the
standard set was not in id order) and a `fields` threshold is
omitted from the hash when no field rule is `similarity` (the
standard JSON probes carry only `exact` fields, so their old
default 0.90 threshold was dead weight in the hash). A check
against a v0.2.0 baseline errors on the hash mismatch — that is
the honesty contract working, not a bug. Re-baseline once
(`baseline --force`); the old baseline is kept as a `.bak` copy.
The tool is local-only and unreleased, so no user is affected.

## What's new in v0.2.0

- **Repeat sampling + UNSTABLE verdict** (the flagship fix): 3
  samples per probe by default, consensus = first sample when
  stable, noise reported as UNSTABLE and excluded from the index.
  v0.1.0 alerted on any single differing sample — a cry-wolf
  machine against nondeterministic providers.
- **The 11-probe `modeldrift-standard` set** replaces the 4-probe
  example (math, facts, reasoning, format, explanation,
  summarization, refusal, code, instruction).
- **`not_contains` match type**, with baseline-violation refusal.
- **Endpoint sanitization** (credentials stripped from stored,
  printed, and identity URLs).
- **Index provenance** (probe-set hash + endpoint on every entry).
- **Threshold validation + clearer help** (index 0–100 vs probe
  similarity 0–1).

Breaking change, stated plainly: v0.1.0 baselines are invalid
under v0.2.0, because the probe-set hash now covers `samples` and
the default set changed. Re-baseline (`baseline --force`) once.
The tool is local-only and unreleased, so no user is affected.
