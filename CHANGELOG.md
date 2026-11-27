# Changelog

## 0.4.0 - 2026-11-27

- Native Anthropic Messages API: `--api-style auto|openai|anthropic`, key read from `ANTHROPIC_API_KEY`. Tested against a fake server only; not yet tried against the live API.
- 0.3.0 was never published, so 0.4.0 is the first PyPI release and includes everything listed under 0.3.0.

## 0.3.0 - 2026-11-08

Not published; folded into 0.4.0.

- `modeldrift` CLI that runs a fixed probe set and fixed evals against provider models and alerts, with a diff, when outputs shift beyond a threshold.
- `calibrate` command for a per-probe noise profile.
- Output-length shifts are reported as informational, not as drift.
- Markdown report format and a weekly GitHub Actions example.
