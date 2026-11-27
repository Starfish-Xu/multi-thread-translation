from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "multi-thread-translation" / "skills" / "multi-thread-translation"
sys.path.insert(0, str(SKILL / "scripts"))

from fixtures.generate import small


@pytest.fixture(scope="session")
def sample_pdf(tmp_path_factory):
    return small(tmp_path_factory.mktemp("fixtures") / "sensor.pdf")


@pytest.fixture(autouse=True)
def budget_root(tmp_path, monkeypatch):
    monkeypatch.setenv("MTT_STATE_ROOT", str(tmp_path / "runtime"))
