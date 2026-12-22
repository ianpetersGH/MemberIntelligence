"""Pytest fixtures for the manual seed inlet.

Helpers live in :mod:`seed_fixtures` rather than here: two ``conftest`` modules in one
workspace collide under pytest's prepend import mode, and a test suite that only passes
when run one package at a time is not passing.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from seed_fixtures import MEMBER_YAML, SEED_YAML, make_adapter

from mip_contracts.testing import InMemoryStore
from mip_ingest import ManualSeedAdapter


@pytest.fixture
def store() -> InMemoryStore:
    return InMemoryStore()


@pytest.fixture
def vault_root(tmp_path: Path) -> Path:
    return tmp_path / "vault"


@pytest.fixture
def seed_file(tmp_path: Path) -> Path:
    path = tmp_path / "person.yaml"
    path.write_text(SEED_YAML)
    return path


@pytest.fixture
def member_file(tmp_path: Path) -> Path:
    path = tmp_path / "member.yaml"
    path.write_text(MEMBER_YAML)
    return path


@pytest.fixture
def adapter(seed_file: Path, vault_root: Path) -> ManualSeedAdapter:
    return make_adapter(seed_file, vault_root=vault_root)
