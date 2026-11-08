# Round 4 -- packaging pass ("the stranger's first hour"), done in round 5

Round 4 was never written down for this repo, so the packaging pass was done
at the start of round 5. Honest note on method: no sub-agent tool was
available, so one author played each specialist in turn and ran real commands
for each. Every finding below names the command that showed it. Nothing was
uploaded, tagged or pushed.

## Specialists and findings

| Specialist | Finding | Command that showed it | Fixed? |
|---|---|---|---|
| Release/packaging engineer | `license = { text = "MIT" }` plus a License classifier is the deprecated style; setuptools 84 warns | `python -m build --no-isolation` on the old tree | Yes: `license = "MIT"`, `license-files`, classifier removed, `setuptools>=77` in build-system |
| Release/packaging engineer | Wheel had no `py.typed`, so type checkers ignored its inline types | `unzip -l dist/*.whl` | Yes: shipped, plus `Typing :: Typed`; mypy 2.4.1 now reports 0 errors on the package (was 12) |
| Release/packaging engineer | sdist carried `tests/*.py` but not `conftest.py`, helpers, fixtures or goldens, so its tests could not run | `tar tzf dist/*.tar.gz` | Yes: `MANIFEST.in` |
| Supply-chain reviewer | Declared dependencies: none; import check in clean venvs | `venv/bin/python -I -c "import modeldrift"` on 3.11, 3.12, 3.13 | Nothing to fix; stdlib only |
| Supply-chain reviewer | Wheel and sdist contain no secrets, personal paths or junk | `unzip -p ... | grep` for home paths and tokens (see ROUND5.md for the final run) | Clean |
| First-time user | README told people to `pip install ~/workspace/modeldrift` | read README | Yes: "install from a checkout" and says plainly it is not on PyPI |
| First-time user | `--version` printed a bare number | `modeldrift --version` | Yes: names the version and the author |
| Docs/DX writer | Metadata consistency: author, license, version, python_requires across pyproject, METADATA, LICENSE, README, CHANGELOG, `__version__` | `unzip -p whl '*/METADATA'`; test `test_author_is_exactly_the_company_everywhere`, `test_version_is_consistent_in_pyproject_and_changelog` | Consistent and pinned by tests |
| CI/CD integrator | No example for scheduled runs or CI summaries | read examples/ | Added `examples/github-workflow.yml` (example only, not run) |
| Windows reviewer (static) | `os.replace` raises PermissionError while another program holds the file; history file opened without O_BINARY; Notepad writes a BOM that made probe files unreadable | read `fsio.py`, `history.py`; `modeldrift probe --probes bom.json` | Yes (never run on Windows) |

## Registry comparison

`pip download modeldrift==0.3.0 --no-deps` and `pip index versions modeldrift`
(2026-11-08): the registry lists no versions of this name. The repo is private
and unpublished, so there is no "old published version" to upgrade from. The
upgrade path was instead tested from the real v0.3.0 code (git commit a55a3d6);
see ROUND5.md. First release number: 0.4.0 (nothing published yet, so it is not
a breaking change for anyone).

## Windows

Static review only. Windows has never been run.
