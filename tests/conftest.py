import os
from pathlib import Path

import pytest

os.environ["PROMPT_DISABLE_SCHEDULER"] = "1"
os.environ.pop("DATABASE_URL", None)
os.environ.pop("LLM_API_KEY", None)
os.environ.pop("OPENAI_API_KEY", None)


@pytest.fixture()
def db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "test.db"
    monkeypatch.setenv("PROMPT_DB", str(path))
    monkeypatch.setenv("PROMPT_DISABLE_SCHEDULER", "1")
    from app import db

    db.reset_connections()
    db.init_db()
    from app.seed import seed_if_empty

    seed_if_empty()
    yield path
    db.reset_connections()
