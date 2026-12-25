"""LINE の許可リストと数値の設定の読み込み。"""

import config
import pytest

ALICE = "U" + "a" * 32
BOB = "U" + "0" * 32


def test_empty_allowlist_means_nobody():
    assert config.parse_allowed_line_users("") == {}


def test_allowlist_with_and_without_names():
    users = config.parse_allowed_line_users(f" {ALICE}:夫 , {BOB} ,")
    assert users[ALICE] == "夫"
    assert set(users) == {ALICE, BOB}
    assert BOB not in users[BOB]


@pytest.mark.parametrize("raw", ["U123", "@line-id", ALICE.replace("U", "C", 1)])
def test_invalid_user_id_is_rejected(raw):
    with pytest.raises(config.ConfigError):
        config.parse_allowed_line_users(raw)


@pytest.mark.parametrize("raw", ["abc", "24", "-1"])
def test_invalid_backup_hour_is_rejected(monkeypatch, raw):
    monkeypatch.setenv("BACKUP_HOUR", raw)
    with pytest.raises(config.ConfigError):
        config._int_env("BACKUP_HOUR", 3, 0, 23)
