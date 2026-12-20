from pathlib import Path

from app import db


def test_local_sqlite_stays_in_project_data(monkeypatch, tmp_path):
    monkeypatch.delenv("PROMPT_DB", raising=False)
    monkeypatch.setattr(db, "using_publish_storage", lambda: False)
    assert db.sqlite_path() == db.DEFAULT_SQLITE


def test_publish_sqlite_uses_directory_outside_app(monkeypatch):
    monkeypatch.delenv("PROMPT_DB", raising=False)
    monkeypatch.setattr(db, "using_publish_storage", lambda: True)
    assert db.sqlite_path() == db.PUBLISH_SQLITE
    assert db.ROOT not in db.PUBLISH_SQLITE.parents
    assert db.PUBLISH_SQLITE != db.DEFAULT_SQLITE


def test_prepare_sqlite_keeps_existing_publish_db(monkeypatch, tmp_path):
    target = tmp_path / "online" / "prompts.db"
    legacy = tmp_path / "legacy" / "prompts.db"
    target.parent.mkdir()
    legacy.parent.mkdir()
    target.write_bytes(b"online-db")
    legacy.write_bytes(b"legacy-db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(db, "sqlite_path", lambda: target)
    monkeypatch.setattr(db, "DEFAULT_SQLITE", legacy)

    kept = db.prepare_sqlite_storage()

    assert kept == target
    assert target.read_bytes() == b"online-db"


def test_prepare_sqlite_copies_legacy_only_when_publish_db_missing(monkeypatch, tmp_path):
    target = tmp_path / "online" / "prompts.db"
    legacy = tmp_path / "legacy" / "prompts.db"
    legacy.parent.mkdir()
    legacy.write_bytes(b"legacy-db")
    Path(str(legacy) + "-wal").write_bytes(b"legacy-wal")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(db, "sqlite_path", lambda: target)
    monkeypatch.setattr(db, "DEFAULT_SQLITE", legacy)

    prepared = db.prepare_sqlite_storage()

    assert prepared == target
    assert target.read_bytes() == b"legacy-db"
    assert Path(str(target) + "-wal").read_bytes() == b"legacy-wal"
