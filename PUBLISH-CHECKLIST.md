# Publish checklist for modeldrift (plain words)

Nothing here has been run for you. The upload step is yours: you are signed in
to PyPI, and nobody else should do it. None of these steps costs money (the
model-calling parts of the tool are not used).

## What to release

- Version: **0.4.0**. It is the first release: PyPI has no `modeldrift` yet
  (checked 2026-11-08), so it breaks nothing for anyone.
- Author on the package: **Calas Automations Inc.** (name only, no email, no
  GitHub link, because the repo is private).
- Homepage on the package: https://calasautomations.com

## Check these first

1. The name is still free: `pip index versions modeldrift` should say
   "No matching distribution found".
2. You are happy for the code to become public. Uploading to PyPI makes the
   whole package source public to anyone who types `pip download modeldrift`.
   The README, CHANGELOG, LICENSE and `examples/` go with it. `REVIEW.md` and
   `docs/` are NOT included in the package, but they stay in the private repo.
3. The README quick start uses `gpt-x` and `api.example.com`: placeholders, as
   intended. Real runs against a paid provider cost real money; the README says
   so and shows `modeldrift estimate` first.
4. The 'C$29/mo' team-tier line in the README ("What v0.4.0 does NOT do") is
   your pricing idea, not something the tool does. Delete it if you do not want
   a price in a public README.

## Commands (copy one block at a time)

```sh
cd path/to/modeldrift
git status                      # should say: nothing to commit
python3 -m venv /tmp/md-release && source /tmp/md-release/bin/activate
pip install build twine
python -m build                 # makes dist/modeldrift-0.4.0.tar.gz and .whl
twine check dist/*              # both lines must say PASSED
unzip -p dist/*.whl '*/METADATA' | head -8   # Author must be: Calas Automations Inc.
```

Try the built file in a clean place before uploading:

```sh
python3 -m venv /tmp/md-try && /tmp/md-try/bin/pip install dist/modeldrift-0.4.0-py3-none-any.whl
/tmp/md-try/bin/modeldrift --version         # modeldrift 0.4.0 (c) 2026 Calas Automations Inc., MIT License
cd /tmp && /tmp/md-try/bin/modeldrift init && /tmp/md-try/bin/modeldrift estimate
```

Optional dress rehearsal (a throwaway copy of PyPI, free):
`twine upload --repository testpypi dist/*`

The real upload (YOUR step):

```sh
twine upload dist/*
```

You cannot undo a PyPI upload of a version number (you can only "yank" it), so
do the checks above first. After uploading, in a fresh folder run
`pip install modeldrift` and `modeldrift --version`.

## Not tested (be aware)

- Windows and macOS: never run. Python 3.9 and 3.10: only syntax-checked.
- The Prometheus, JUnit and Markdown outputs and the example GitHub workflow
  were checked with local parsers and tests, not against real Prometheus, a
  real CI system, or GitHub.
- No real model provider was ever called; every number comes from a local
  fake server.
