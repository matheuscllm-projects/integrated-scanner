"""Nenhum teste consulta a lista de coleções na internet."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture(autouse=True)
def _no_set_list_lookup(monkeypatch):
    import run_integrated
    monkeypatch.setattr(run_integrated, "fetch_groups", lambda: None)
