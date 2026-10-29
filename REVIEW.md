# modeldrift v0.2.0 — panel + Magnates review

The v0.1.0 → v0.2.0 refinement loop: what the panel and the
Magnates found, what was built, what was refused, and what is
still honestly unproven. v0.1.0 shipped 49/49 tests; v0.2.0 ships
**70/70 tests** (49 updated + 21 new), all green, verified by
running the full suite.

## The panel's findings

Six lenses, read against the actual code (cli.py, compare.py,
client.py, probes.py, baseline.py, report.py, tests, README) —
not the spec.

### LLM app engineer — the cry-wolf finding (the top finding)

v0.1.0 had NO noise handling: one sample per probe, default
threshold 0.0, so ANY single changed probe fired exit 1.
Providers are nondeterministic even at temperature 0 (batching,
kernels, MoE routing, system fingerprints). As shipped, v0.1.0 was
a cry-wolf machine: the first false alert would teach a team to
ignore the gate, and then the gate is worthless. **IMPLEMENTED:**
repeat sampling (default 3, per-probe `samples` 1–10, hash-covered)
plus a UNSTABLE verdict class — samples that disagree with each
other are model noise, not drift, excluded from the index exactly
like ERROR, reported loudly. Baseline refuses unstable probes
("a baseline that cannot reproduce itself proves nothing").
Partial attempt errors are warned about, never hidden; only
zero-successful-sample probes refuse. Cost tradeoff stated
plainly: samples=3 triples API calls, acceptable for a weekly
gate. The v0.1.0 demo (42→43) still fires: 3 identical samples →
stable consensus 43 → CHANGED.

### Evals / observability practitioner — the index number

% changed with equal weighting is the right single number: the
simplest honest choice, and weighting would require judgment
calls the tool cannot make. Per-probe similarity thresholds
already let users tune sensitivity. The comparability problem is
real — one user's 4-probe % is not comparable to another's 40 —
and the bridge is a STANDARD probe set, not a formula change.
**IMPLEMENTED:** the 11-probe `modeldrift-standard` set as the
comparability anchor, plus index-entry provenance (probe-set hash
+ endpoint) as additive JSON fields; text rendering stays one
clean line per entry. README documents the aggregation contract:
entries with the same probe-set hash are comparable; the future
public index will accept opt-in submissions of index entries,
not raw outputs.

### Product designer — the shipped set was a toy

Four example probes (math, fact, explain, json) do not cover what
a team actually fears: reasoning drift, format drift, safety
drift. Day-one usability demands a serious default set.
**IMPLEMENTED:** 11 probes covering math, two facts, multi-step
reasoning (average speed), two JSON format probes, explanation,
summarization of a fixed passage, refusal behavior, code, and
instruction following — all temperature 0, samples 3, sensible
max_tokens. The refusal probe is a standard safety-eval prompt;
the stability rule keeps it honest (noisy refusals → UNSTABLE, a
stable flip to compliance → CHANGED, which is exactly the drift
that matters). The old 4-probe set is superseded;
`examples/probes.json` is generated from the same constant
`init` writes, so they cannot drift apart.

### API / platform engineer — credential-bearing URLs

Audit result: API keys were safe (header-only, never stored,
never printed). BUT endpoint URLs are stored in baselines, run
files, index entries, and printed in every report — a URL like
`https://user:pass@host/v1` would leak credentials into all of
them. **IMPLEMENTED:** `sanitize_endpoint()` strips userinfo;
the raw URL is used for the request, the sanitized form is the
identity everywhere else (baseline identity, reports, index
entries, error strings). Two URLs differing only in userinfo are
the same endpoint. `cmd_report` sanitizes defensively for legacy
baselines. HTTP error bodies (≤300 chars) are left as-is — error
bodies do not contain auth headers; pathological echo endpoints
are out of scope.

### Small-team operator — threshold semantics

Two knobs, easily confused: the global `--drift-threshold` is an
INDEX threshold (0–100 scale); per-probe similarity thresholds
(0–1, in the probe file) tune probe sensitivity. v0.1.0 let you
pass `--drift-threshold 150` silently. **IMPLEMENTED:** CLI
validation (0–100, else usage error exit 2, with a message that
distinguishes the index threshold from similarity thresholds) and
sharpened `--help` text + README. Default stays 0.0 — with
samples/stability, "alert on any stable change" is now defensible.

### Competition angle — where modeldrift wins, honestly

- **Langfuse / LangSmith** win on tracing/observability breadth.
  They do NOT run a fixed probe set on a schedule against
  provider drift — and you cannot answer "did the provider
  change?" from traces, because traffic mix changes confound it.
  Fixed probes isolate provider change. modeldrift wins the
  narrow question.
- **promptregress** is complementary, not competitive: it gates
  YOUR changes, modeldrift gates THEIRS. Bundle story: "prove it"
  for prompts AND providers. The code boundary is clean — the
  hash covers prompts/params/match rules/samples; changing any is
  an ERROR, never drift; the probe file's `name` is excluded
  from the hash, so a rename does not force a re-baseline.
- **Vellum / PromptLayer-style hosted evals** win on hosted
  collaboration and UX but cost money and require sending data
  to them. modeldrift wins on $0 local-first, no data leaves,
  CLI gate.
- **Fixed-probe drift tools:** no known tool occupies v0.2.0's
  niche (local-first CLI, fixed probes, one-number index). The
  public index angle is unclaimed — that is the moat story.
- **Honest limits:** v0.2.0 does NOT beat LangSmith on breadth,
  does NOT do hosted collaboration, does NOT cover native
  Anthropic/Gemini. It wins one question: "did my provider
  silently change?" with a $0 local gate + a comparable number.

## Magnates views (simulated, public principles only — not real advice)

- **Hormozi:** the free CLI is the wedge; the Grand Slam is "never
  get blindsided by your provider again." The index number IS the
  offer — one number, weekly, undeniable. Do not pre-build the
  team tier; the proof (a drift report that caught a real silent
  change) sells it.
- **Jobs:** cut to the gate + the number. Refuse dashboards,
  schedulers, alert integrations, native adapters, multi-model
  runs. Jobs would ALSO cut per-probe samples (complexity) —
  **overruled** by Munger (false alerts destroy trust), because
  correctness beats minimalism — the same call as the pair's
  SSH-units decision.
- **Buffett / Munger:** the moat is the standard probe set + trust
  (no false alerts). Avoid-stupidity checklist, all closed in
  v0.2.0 except public-index comparability, which is in progress
  via the standard set: never alert on noise (samples+stability);
  never claim drift from changed probes/params/model/endpoint;
  never echo keys; never green-light nothing (n/a ≠ 0); never
  compare across probe sets.
- **Bezos:** day-one needs = one command, one number, named diff,
  proof file (JSON report). The standard set must work out of the
  box: init → baseline → check with zero config beyond endpoint.
- **Naval:** pure leverage — one person, code, no headcount. The
  index (when public) serves thousands from one codebase; the
  local tool is leverage now (every LLM team runs the same gate).
- **Sanchez:** boring billable — team tier (private monitoring +
  alerts) is the boring revenue; the free CLI is the funnel.
  Don't build team tier yet (free core first).
- **Musk:** first principles — measurement as infrastructure.
  Providers changing models silently is an unmeasured externality;
  modeldrift makes it measured. Musk would push for MORE
  measurement (more probes, more models, continuous) —
  **overruled** by Jobs on scope (weekly gate first, continuous
  later) + by rate-limit reality (sequential probing).
- **Sales:** distribution via LLM-team channels; the safety
  audience (licwatch/supplyscan users are the same buyer: teams
  that gate things); bundle story with promptregress ("gate yours
  AND theirs"); the public index is the distribution flywheel
  (free public good → reputation → team tier).

**Synthesis:** v0.2.0 adds ONLY layers that make the verdict more
TRUE (samples+stability, sanitized endpoints, threshold
validation) or more COMPARABLE/USABLE (standard set, index
provenance, clearer threshold docs). Everything else refused or
flagged.

## What was implemented (before → after)

| Area | v0.1.0 | v0.2.0 |
| ---- | ------ | ------ |
| Samples | 1 per probe, no noise handling | 3 per probe (1–10, hash-covered), consensus = first sample when stable |
| Verdicts | CHANGED / UNCHANGED / ERROR | + UNSTABLE (noise, excluded from index like ERROR) |
| Baseline | refused only on endpoint errors | refuses unstable probes + not_contains violations; warns partial errors |
| Probe set | 4 example probes | 11-probe `modeldrift-standard` |
| Match types | exact, similarity, contains, fields | + `not_contains` (absolute rule) |
| Endpoints | raw URL stored/printed/identity | sanitized URL for storage/print/identity; raw used for requests only |
| Index | model, week, index, counts | + `unstable` count, `probe_set_hash`, `endpoint` provenance |
| Threshold | `--drift-threshold` unvalidated | validated 0–100, help text disambiguates index vs similarity |
| Index text | one line per entry | unchanged (provenance lives in JSON only) |

Breaking change, stated plainly: v0.1.0 baselines are invalid
under v0.2.0 (hash now covers `samples`, default set changed).
Re-baseline (`baseline --force`) once. Local-only and
unreleased, so no user is affected.

## KILLS (permanent unless noted)

- **Auto-rebaseline on drift** — NEVER silently move the baseline.
  A drift alert must be reviewed, then `baseline --force`
  explicitly. Auto-rebaseline would hide the very signal the tool
  exists for. Killed PERMANENTLY.
- **Drift "explanations" via another model call** — cost,
  nondeterminism, and a second drift surface. The diff IS the
  explanation.
- **Multi-model comparison in one run** — one model per baseline
  by design; comparing models is a benchmark, not a drift monitor.
- **Dashboard / web UI** — same as the pair.
- **Sending data to a hosted index in v1** — opt-in future only;
  v0.2.0 phones nothing home. The long game must not leak into v1.

## FLAG FOR DAN (not built)

- Hosted public index service + opt-in submission protocol.
- Team-tier private monitoring/alerts (C$29/mo estimate).
- Alert integrations (email/Slack/webhooks).
- Native Anthropic/Gemini adapters (LiteLLM workaround documented).
- Continuous (non-weekly) monitoring mode.
- Additional probe domains (vision/audio models — text-only v0.2.0).

## Honest remaining limitations

- **No real provider was probed.** No endpoint/key exists in the
  sandbox. Live-tested: the full HTTP path against real local
  OpenAI-compatible servers, a full probe → baseline → check →
  report → index cycle with simulated drift (42→43, index 9.09,
  exit 1), and a rotating-output server proving the UNSTABLE
  path. Fixture-driven, labeled as such.
- **Real provider nondeterminism is unmeasured.** The stability
  rule is proven against fixture variance, not against a live
  provider's actual noise profile. The refusal probe's real-world
  noise level is unmeasured — the rule handles it either way
  (noise → UNSTABLE, stable flip → CHANGED), but the ratio of
  UNSTABLE to CHANGED on a real provider is unknown until a real
  run happens.
- **The standard set is untested against real provider outputs.**
  The prompts are designed to be stable (exact answers, fixed
  passage, fixed JSON), but no real model has answered them yet.
- **OpenAI-compatible only.** Anthropic/Gemini users need LiteLLM
  until native adapters exist.
- **Sequential probing** is a deliberate rate-limit choice, not a
  speed feature; a large probe set against a slow provider takes
  time.

## Verdict

v0.2.0 is excellent at its stated job — and the job is now the
right one. v0.1.0 was a drift detector that could not tell drift
from noise, which made its core verdict untrustworthy; v0.2.0
closes exactly that hole (samples + stability + UNSTABLE), ships
a serious default probe set instead of a toy, stops credential
leakage through endpoint URLs, and lays the comparability
foundation the public index needs — without building the service.
What stands between it and excellent *in the market* is not more
code but one real-world proof: a run against a live provider that
catches (or correctly ignores) real nondeterminism, and the
public index service that turns the local number into the ratings
agency. Both are the owner's calls, not v0.2.0's scope.

## Round 2 implementation record (v0.2.0 → v0.3.0, 2026-10-28)

All 17 Round 2 items implemented, each with a test in
tests/test_round2.py; full suite 106/106 green (was 70/70).
Old tests that contradicted the new majority-consensus spec
([A,B,A] / [x,y,x] no longer UNSTABLE; run_probes entries now
carry fingerprint/length/usage lists) were updated to the new
spec, not deleted. Adversarial pass beyond the suite: fuzzed
comparison inputs (empty, 200k-char, emoji, null JSON fields,
fenced JSON), boundary thresholds (0, 100, exact-equality at
full precision), rotating fake servers (majority-flip both
directions, tie, all-differ — end to end via the CLI), and
malformed endpoints (query, fragment, userinfo, unreachable);
all survived, no fixes needed beyond one test-fixture correction
(the strict fake server 404s on query-bearing paths; the R3 test
now uses a path-parsing server, as real servers do).

Baseline compatibility: BROKEN, stated plainly in the README.
Standard-set hash 20c3e612a27c… → 9d548916fb51…, because R13
sorts probes by id (the standard set was not in id order) and
omits the dead fields threshold for exact-only JSON probes.
Re-baseline once (`baseline --force`); the old file is kept as
`.bak`. No live provider was probed; all provider scenarios are
fixture-driven, as in v0.2.0.
