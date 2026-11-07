"""Run every test in its own empty working directory.

modeldrift's default file names are relative (`./modeldrift-*.json*`);
without this, a test that omits a path flag would write into the
repository checkout.
"""

import pytest


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
