from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.storage_check import REQUIRED_DIRS
from app.main import create_app


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    for rel in REQUIRED_DIRS:
        (tmp_path / rel).mkdir(parents=True, exist_ok=True)
    return Settings(environment="test", log_level="DEBUG", storage_root=tmp_path)


@pytest.fixture
def app(settings: Settings) -> FastAPI:
    return create_app(settings)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client
