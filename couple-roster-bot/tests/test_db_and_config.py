from __future__ import annotations

from pathlib import Path

import pytest
import sqlalchemy as sa

from app import cli
from app.config import ConfigError, Settings, parse_allowed_users
from app.db import engine as db

U1 = "U" + "1" * 32
U2 = "U" + "2" * 32


def _tables(url: str) -> set[str]:
    eng = db.make_engine(url)
    try:
        return set(sa.inspect(eng).get_table_names())
    finally:
        eng.dispose()


def test_migrations_upgrade_downgrade_upgrade(db_url: str) -> None:
    db.upgrade(db_url)
    assert {"entries", "entry_history", "processed_events"} <= _tables(db_url)
    db.downgrade(db_url, "base")
    assert _tables(db_url) <= {"alembic_version"}
    db.upgrade(db_url)
    assert "entries" in _tables(db_url)


def test_sqlite_uses_wal(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'sub' / 'roster.db'}"
    db.upgrade(url)
    eng = db.make_engine(url)
    with eng.connect() as conn:
        assert conn.execute(sa.text("PRAGMA journal_mode")).scalar() == "wal"
        assert conn.execute(sa.text("PRAGMA foreign_keys")).scalar() == 1
    eng.dispose()


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("postgres://u:p@h/db", "postgresql+psycopg://u:p@h/db"),
        ("postgresql://u:p@h/db", "postgresql+psycopg://u:p@h/db"),
        ("postgresql+psycopg://u:p@h/db", "postgresql+psycopg://u:p@h/db"),
        ("sqlite:///data/roster.db", "sqlite:///data/roster.db"),
    ],
)
def test_normalize_url(url: str, expected: str) -> None:
    assert db.normalize_url(url) == expected


def test_redact_hides_password() -> None:
    assert db.redact("postgresql://user:s3cr%40t@host/db") == "postgresql+psycopg://user:***@host/db"


def test_parse_allowed_users() -> None:
    assert parse_allowed_users(f"{U1}:夫, {U2}:妻,") == {U1: "夫", U2: "妻"}
    assert parse_allowed_users(U1) == {U1: "…1111"}
    assert parse_allowed_users("") == {}
    with pytest.raises(ConfigError):
        parse_allowed_users("not-a-user-id:夫")


def test_settings_from_env_defaults() -> None:
    s = Settings.from_env({})
    assert s.database_url == "sqlite:///data/roster.db"
    assert s.is_sqlite
    assert not s.line_configured
    assert s.allowed_users == {}
    s2 = Settings.from_env({"DATABASE_URL": "postgresql://u:p@h/db", "APP_ENV": "prod", "ALLOWED_LINE_USER_IDS": f"{U1}:夫"})
    assert not s2.is_sqlite
    assert s2.is_prod
    assert s2.display_name(U1) == "夫"


def test_cli_add_and_search(db_url: str, capsys: pytest.CaptureFixture[str]) -> None:
    settings = Settings(database_url=db_url)
    assert cli.main(["migrate"], settings) == 0
    assert cli.main(
        ["add", "--name", "山田太郎", "--address", "東京都千代田区", "--relation", "親戚", "--postal", "1000001"],
        settings,
    ) == 0
    assert cli.main(["add", "--name", "x", "--address", "y", "--relation", "親戚", "--postal", "12"], settings) == 2
    assert cli.main(["search", "山田"], settings) == 0
    out = capsys.readouterr().out
    assert "山田太郎" in out
    assert "100-0001" in out
    assert "-- 1 件" in out


def test_settings_sheets_and_backup_from_env() -> None:
    s = Settings.from_env(
        {
            "SHEETS_SPREADSHEET_ID": "sid",
            "GOOGLE_APPLICATION_CREDENTIALS": "/config/sa.json",
            "SHEETS_ALLOWED_SHARE_EMAILS": " A@example.com, b@example.com ,",
            "BACKUP_SCHEDULE_ENABLED": "true",
            "BACKUP_HOUR": "4",
        }
    )
    assert s.sheets_configured
    assert s.sheets_sheet_name == "名簿"
    assert s.sheets_allowed_share_emails == {"a@example.com", "b@example.com"}
    assert s.sheets_url == "https://docs.google.com/spreadsheets/d/sid/edit"
    assert s.backup_schedule_enabled and s.backup_hour == 4 and s.backup_keep == 14
    assert not Settings.from_env({"SHEETS_SPREADSHEET_ID": "sid"}).sheets_configured
    oauth = {"SHEETS_SPREADSHEET_ID": "sid", "GOOGLE_OAUTH_CLIENT_ID": "c", "GOOGLE_OAUTH_CLIENT_SECRET": "s",
             "GOOGLE_OAUTH_REFRESH_TOKEN": "r"}
    assert Settings.from_env(oauth).sheets_configured
    assert not Settings.from_env({}).backup_schedule_enabled


@pytest.mark.parametrize(("name", "value"), [("BACKUP_HOUR", "25"), ("BACKUP_KEEP", "x"), ("PURGE_AFTER_DAYS", "0")])
def test_settings_rejects_bad_numbers(name: str, value: str) -> None:
    with pytest.raises(ConfigError, match=name):
        Settings.from_env({name: value})


def test_cli_export_without_config(db_url: str, capsys: pytest.CaptureFixture[str]) -> None:
    settings = Settings(database_url=db_url)
    db.upgrade(db_url)
    assert cli.main(["export"], settings) == 1
    assert "SHEETS_SPREADSHEET_ID" in capsys.readouterr().out
