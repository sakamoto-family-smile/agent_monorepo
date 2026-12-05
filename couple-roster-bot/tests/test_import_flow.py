"""取り込みの流れ: LINE の「取り込み」→ 確認画面の API → 確定 → 書き出し直し。SQLite と Postgres で流す。"""
from __future__ import annotations

from pathlib import Path

import pytest
import sqlalchemy as sa

from app import backup
from app.cli import main as cli_main
from app.db.tables import entry_history, import_rows, imports
from app.importer import store
from app.repositories import entries as repo

from conftest import LIFF_ID, WIFE, Env, add, auth, make_input

SHEET = "名簿"


async def _export(env: Env) -> list[list[str]]:
    await env.send("書き出し")
    return env.sheets.sheets[SHEET]


def _new_row(sheet: list[list[str]], **values: str) -> list[str]:
    header = sheet[0]
    row = [""] * len(header)
    for k, v in values.items():
        row[header.index(k)] = v
    return row


async def _start_import(env: Env) -> int:
    messages = await env.send("取り込み")
    assert len(messages) == 2, messages
    uri = messages[1]["contents"]["body"]["contents"][0]["action"]["uri"]
    assert uri.startswith(f"https://liff.line.me/{LIFF_ID}?import=")
    return int(uri.rsplit("=", 1)[1])


async def test_round_trip_edit_and_add(env: Env) -> None:
    a = add(env.engine, name="山田 太郎")
    add(env.engine, name="佐藤 花子", kana="さとう はなこ", postal_code="530-0001", address1="大阪府大阪市北区梅田1-1")
    sheet = await _export(env)
    col = sheet[0].index
    yamada = next(r for r in sheet if r[col("名前")] == "山田 太郎")
    yamada[col("住所")] = "東京都港区芝公園4-2-8"
    sheet.append(_new_row(sheet, 名前="鈴木 一郎", 住所="愛知県名古屋市中区1-1", 間柄="友人"))

    import_id = await _start_import(env)
    assert "新規 1・更新 1・変更なし 1" in env.line.replies[-1][1][0]["text"]

    res = await env.client.get(f"/api/liff/imports/{import_id}", headers=auth("token-wife"))
    assert res.status_code == 200
    data = res.json()
    assert data["import"]["created_by"] == "夫"
    kinds = {r["kind"]: r for r in data["rows"]}
    assert set(kinds) == {"new", "update"}  # 変更なしの行は出さない
    assert kinds["update"]["current"]["address1"] == "東京都千代田区千代田1-1"
    assert kinds["update"]["data"]["address1"] == "東京都港区芝公園4-2-8"
    assert kinds["new"]["data"]["relation"] == "友人・知人"

    res = await env.client.post(f"/api/liff/imports/{import_id}/apply", json={}, headers=auth("token-wife"))
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["created"], body["updated"], body["skipped"]) == (1, 1, 1)
    assert body["export"]["ok"] is True

    with env.engine.connect() as conn:
        updated = repo.get(conn, a.id)
        actions = [r[0] for r in conn.execute(sa.select(entry_history.c.action).order_by(entry_history.c.id))]
        leftovers = conn.execute(sa.select(sa.func.count()).select_from(import_rows).where(import_rows.c.data.is_not(None))).scalar_one()
    assert updated is not None and updated.address1 == "東京都港区芝公園4-2-8" and updated.updated_by == WIFE
    assert actions.count("import") == 2
    assert leftovers == 0  # 確定したら行の中身は消す
    # 書き出し直したので、新しい行にも id が付き、次の書き出しは止まらない
    new_sheet = env.sheets.sheets[SHEET]
    suzuki = next(r for r in new_sheet if r[col("名前")] == "鈴木 一郎")
    assert suzuki[col("id")].isdigit()
    assert "書き出しました" in (await env.send("書き出し"))[0]["text"]
    # 確定済みはもう開けない
    assert (await env.client.get(f"/api/liff/imports/{import_id}", headers=auth())).status_code == 410
    assert (await env.client.post(f"/api/liff/imports/{import_id}/apply", json={}, headers=auth())).status_code == 410


async def test_pasted_list_with_duplicates_needs_choice(env: Env) -> None:
    existing = add(env.engine, name="山田 太郎", postal_code=None, address1="東京都千代田区千代田1-1")
    env.sheets.sheets[SHEET] = [
        ["氏名", "〒", "住所1", "住所2", "続柄"],
        ["山田太郎", "", "東京都千代田区千代田一丁目1番", "", "親戚"],  # 同じ人 → 既定で取り込まない
        ["山田 太郎", "", "北海道札幌市中央区1-1", "", "親戚"],  # 同じ人かも → 選ぶ
        ["田中 次郎", "100-0005", "東京都千代田区丸の内1-1", "ビル 3F", "仕事"],
    ]
    import_id = await _start_import(env)
    assert "扱いを選ぶ行が 1 行" in env.line.replies[-1][1][0]["text"]
    rows = (await env.client.get(f"/api/liff/imports/{import_id}", headers=auth())).json()["rows"]
    suspect = next(r for r in rows if r["default_action"] is None)
    assert suspect["choices"] == ["create", "update", "skip"]
    assert suspect["matches"][0]["entry_id"] == existing.id

    res = await env.client.post(f"/api/liff/imports/{import_id}/apply", json={}, headers=auth())
    assert res.status_code == 422
    assert "3行目" in res.json()["message"]
    bad = await env.client.post(
        f"/api/liff/imports/{import_id}/apply", json={"decisions": {str(rows[0]["id"]): "delete"}}, headers=auth()
    )
    assert bad.status_code == 422

    res = await env.client.post(
        f"/api/liff/imports/{import_id}/apply", json={"decisions": {str(suspect["id"]): "update"}}, headers=auth()
    )
    assert res.status_code == 200, res.text
    assert (res.json()["created"], res.json()["updated"], res.json()["skipped"]) == (1, 1, 1)
    with env.engine.connect() as conn:
        moved = repo.get(conn, existing.id)
        tanaka = repo.search(conn, "田中", limit=5).items[0]
    assert moved is not None and moved.address1 == "北海道札幌市中央区1-1"
    assert tanaka.relation == "仕事関係" and tanaka.address2 == "ビル 3F" and tanaka.postal_code == "100-0005"
    # 貼り付けた表 (id 列なし) は書き出し直しで名簿の形になる
    assert env.sheets.sheets[SHEET][0][-1] == "version"


async def test_stale_import_changes_nothing(env: Env) -> None:
    a = add(env.engine)
    sheet = await _export(env)
    col = sheet[0].index
    sheet[1][col("メモ")] = "シートで直した"
    sheet.append(_new_row(sheet, 名前="新しい人", 住所="京都府", 間柄="親戚"))
    import_id = await _start_import(env)
    # 確認画面を開いている間に、もう一人がフォームで同じ人を直した
    with env.engine.begin() as conn:
        repo.update(conn, a.id, make_input(note="フォームで直した"), WIFE, env.clock(), expected_version=1)
    res = await env.client.post(f"/api/liff/imports/{import_id}/apply", json={}, headers=auth())
    assert res.status_code == 409
    with env.engine.connect() as conn:
        assert repo.search(conn, "新しい人", limit=5).total == 0  # 途中まで入ったりしない
        assert repo.get(conn, a.id).note == "フォームで直した"  # type: ignore[union-attr]


async def test_import_expires_after_24h(env: Env) -> None:
    add(env.engine)
    sheet = await _export(env)
    sheet.append(_new_row(sheet, 名前="新しい人", 住所="京都府"))
    import_id = await _start_import(env)
    env.clock.advance(hours=25)
    assert (await env.client.get(f"/api/liff/imports/{import_id}", headers=auth())).status_code == 410
    with env.engine.begin() as conn:
        assert store.expire_old(conn, env.clock()) == 1
        status = conn.execute(sa.select(imports.c.status).where(imports.c.id == import_id)).scalar_one()
        left = conn.execute(
            sa.select(sa.func.count()).select_from(import_rows).where(
                import_rows.c.import_id == import_id, import_rows.c.raw.is_not(None)
            )
        ).scalar_one()
    assert status == "expired"
    assert left == 0


async def test_import_messages_for_edge_cases(env: Env) -> None:
    add(env.engine)
    await _export(env)
    assert "変更はありませんでした" in (await env.send("取り込み"))[0]["text"]
    env.sheets.sheets[SHEET] = [["電話", "メール"], ["1", "a"]]
    assert "見出し" in (await env.send("取り込み"))[0]["text"]
    env.sheets.sheets[SHEET] = [["名前", "住所"]]
    assert "取り込む行がありません" in (await env.send("取り込み"))[0]["text"]
    from app.sheets.client import Permission

    env.sheets.perms.append(Permission("anyone", "reader", None))
    assert "共有が広すぎる" in (await env.send("取り込み"))[0]["text"]


async def test_import_without_liff_points_to_cli(env: Env) -> None:
    add(env.engine)
    sheet = await _export(env)
    sheet.append(_new_row(sheet, 名前="新しい人", 住所="京都府"))
    env.set_settings(liff_id="")
    messages = await env.send("取り込み")
    assert "python -m app.cli import-apply" in messages[0]["text"]


async def test_export_message_suggests_import(env: Env) -> None:
    add(env.engine)
    sheet = await _export(env)
    sheet.append(_new_row(sheet, 名前="新しい人", 住所="京都府"))
    text = (await env.send("書き出し"))[0]["text"]
    assert "「取り込み」" in text


async def test_snapshot_before_apply_on_sqlite(env: Env) -> None:
    if not env.deps.settings.is_sqlite:
        pytest.skip("SQLite のときだけ")
    add(env.engine)
    sheet = await _export(env)
    sheet.append(_new_row(sheet, 名前="新しい人", 住所="京都府"))
    import_id = await _start_import(env)
    await env.client.post(f"/api/liff/imports/{import_id}/apply", json={}, headers=auth())
    directory = backup.backup_dir(env.deps.settings)
    assert directory is not None
    assert (directory / f"pre-import-{import_id:06d}.db").exists()


def test_cli_import_csv(db_url: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from app.config import Settings
    from app.db import engine as db

    settings = Settings(database_url=db_url, backup_dir=str(tmp_path / "bk"))
    db.upgrade(db_url)
    csv_path = tmp_path / "nenga.csv"
    csv_path.write_bytes(
        "氏名,フリガナ,〒,住所1,続柄\r\n山田 太郎,ヤマダ タロウ,1000001,東京都千代田区1-1,親戚\r\n"
        "山田 太郎,,,北海道,親戚\r\n佐藤,,,大阪府,\r\n".encode("cp932")
    )
    assert cli_main(["import-csv", str(csv_path)], settings) == 0
    assert "新規 2・重複の疑い 1" in capsys.readouterr().out
    assert cli_main(["import-csv", str(csv_path), "--apply"], settings) == 0
    out = capsys.readouterr().out
    assert "扱いを選ぶ行 1 行は取り込みません" in out
    assert "applied: 登録 2・更新 0・取り込まない 1" in out
    assert cli_main(["import-csv", str(tmp_path / "none.csv")], settings) == 2
    assert cli_main(["import-apply", "1"], settings) == 0  # 最初の下書き (読み取りだけ) は既定で確定できる
    assert "applied" in capsys.readouterr().out
    assert cli_main(["import-apply", "1"], settings) == 1  # 確定済み


async def test_unknown_import(env: Env) -> None:
    assert (await env.client.get("/api/liff/imports/999", headers=auth())).status_code == 404
    assert (await env.client.post("/api/liff/imports/999/apply", json={}, headers=auth())).status_code == 404
    res = await env.client.post("/api/liff/imports/1/apply", json={"decisions": {"x": "skip"}}, headers=auth())
    assert res.status_code == 422


async def test_import_requires_allowed_user(env: Env) -> None:
    assert (await env.client.get("/api/liff/imports/1", headers=auth("token-stranger"))).status_code == 403
