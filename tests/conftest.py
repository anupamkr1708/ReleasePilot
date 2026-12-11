import pytest
from fastapi.testclient import TestClient
from .helpers import AppBackend, load_app


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("RP_STATE", str(tmp_path / "state"))
    from releasepilot.core import L

    monkeypatch.setitem(L, "poll_seconds", 0)  # in-process tests need no real waiting
    for k in (
        "GEMINI_API_KEY",
        "GROQ_API_KEY",
        "GITHUB_PERSONAL_ACCESS_TOKEN",
        "LANGSMITH_API_KEY",
    ):
        monkeypatch.delenv(k, raising=False)


@pytest.fixture
def env(tmp_path):
    """(TestClient, backend adapter, db path) for the REAL target backend."""
    db = tmp_path / "q.sqlite"
    with TestClient(load_app(db).app) as c:
        yield c, AppBackend(c), db
