"""Shared pytest fixtures."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from plan_helpers import SAMPLE_PLAN


@pytest.fixture
def sample_copy(tmp_path) -> Path:
    """A writable copy of the sample plan. The original is never modified."""
    dst = tmp_path / "plan.xlsx"
    shutil.copyfile(SAMPLE_PLAN, dst)
    return dst
