# Changelog

## 0.3.0 - 2026-11-08

First release on PyPI.

- `modeldrift` CLI that runs a fixed probe set and fixed evals against provider models and alerts, with a diff, when outputs shift beyond a threshold.
- `calibrate` command for a per-probe noise profile.
- Output-length shifts are reported as informational, not as drift.
- Markdown report format and a weekly GitHub Actions example.
