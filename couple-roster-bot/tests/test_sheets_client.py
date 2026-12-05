"""Google の REST の呼び出し方 (偽のセッションで、送るリクエストを確かめる)。"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest

from app.sheets import client as client_mod
from app.sheets.client import PROTECTION_MARK, GoogleSheetsClient, Permission, SheetsError, build_client

from conftest import make_settings


@dataclass
class FakeResponse:
    status_code: int
    body: Any = None

    @property
    def content(self) -> bytes:
        return b"" if self.body is None else json.dumps(self.body).encode()

    @property
    def text(self) -> str:
        return self.content.decode()

    def json(self) -> Any:
        return self.body


@dataclass
class FakeSession:
    routes: list[tuple[str, str, FakeResponse]]
    calls: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)

    def request(self, method: str, url: str, timeout: int, **kwargs: Any) -> FakeResponse:
        self.calls.append((method, unquote(url), kwargs))
        for m, fragment, res in self.routes:
            if m == method and fragment in unquote(url):
                return res
        raise AssertionError(f"unexpected {method} {url}")


META = {
    "sheets": [
        {"properties": {"sheetId": 0, "title": "Sheet1"}},
        {
            "properties": {"sheetId": 7, "title": "名簿"},
            "protectedRanges": [
                {"protectedRangeId": 11, "description": PROTECTION_MARK},
                {"protectedRangeId": 12, "description": "人が付けた保護"},
            ],
        },
    ]
}


def test_permissions_lowercases_email() -> None:
    session = FakeSession(
        [("GET", "/permissions", FakeResponse(200, {"permissions": [
            {"type": "user", "role": "owner", "emailAddress": "Husband@Example.com"},
            {"type": "anyone", "role": "reader"},
        ]}))]
    )
    perms = GoogleSheetsClient(session, "sa@x").permissions("sid")  # type: ignore[arg-type]
    assert perms == [Permission("user", "owner", "husband@example.com"), Permission("anyone", "reader", None)]
    assert session.calls[0][2]["params"]["supportsAllDrives"] == "true"


def test_read_missing_sheet_returns_empty() -> None:
    session = FakeSession([("GET", "/spreadsheets/sid", FakeResponse(200, {"sheets": []}))])
    assert GoogleSheetsClient(session, None).read("sid", "名簿") == []  # type: ignore[arg-type]


def test_read_quotes_sheet_name() -> None:
    session = FakeSession(
        [
            ("GET", "/values/'名簿'", FakeResponse(200, {"values": [["a", 1]]})),
            ("GET", "/spreadsheets/sid", FakeResponse(200, META)),
        ]
    )
    assert GoogleSheetsClient(session, None).read("sid", "名簿") == [["a", "1"]]  # type: ignore[arg-type]


def test_replace_clears_writes_raw_and_reprotects() -> None:
    session = FakeSession(
        [
            ("GET", "/spreadsheets/sid", FakeResponse(200, META)),
            ("POST", ":clear", FakeResponse(200, {})),
            ("PUT", "/values/'名簿'!A1", FakeResponse(200, {})),
            ("POST", ":batchUpdate", FakeResponse(200, {})),
        ]
    )
    GoogleSheetsClient(session, None).replace("sid", "名簿", [["h"], ["=cmd()"]], (9, 11))  # type: ignore[arg-type]
    methods = [(m, u.split("/v4/spreadsheets/")[-1]) for m, u, _ in session.calls]
    assert methods == [
        ("GET", "sid"),
        ("POST", "sid/values/'名簿':clear"),
        ("PUT", "sid/values/'名簿'!A1"),
        ("POST", "sid:batchUpdate"),
    ]
    put = session.calls[2][2]
    assert put["params"] == {"valueInputOption": "RAW"}
    assert put["json"] == {"values": [["h"], ["=cmd()"]]}
    requests = session.calls[3][2]["json"]["requests"]
    assert requests[0] == {"deleteProtectedRange": {"protectedRangeId": 11}}
    assert all(r.get("deleteProtectedRange", {}).get("protectedRangeId") != 12 for r in requests)
    protect = requests[-1]["addProtectedRange"]["protectedRange"]
    assert protect["warningOnly"] is True
    assert protect["range"]["startColumnIndex"] == 9
    assert protect["range"]["sheetId"] == 7


def test_replace_creates_missing_sheet() -> None:
    session = FakeSession(
        [
            ("GET", "/spreadsheets/sid", FakeResponse(200, {"sheets": []})),
            ("POST", ":clear", FakeResponse(200, {})),
            ("PUT", "!A1", FakeResponse(200, {})),
            ("POST", ":batchUpdate", FakeResponse(200, {"replies": [{"addSheet": {"properties": {"sheetId": 42}}}]})),
        ]
    )
    GoogleSheetsClient(session, None).replace("sid", "名簿", [["h"]], (0, 1))  # type: ignore[arg-type]
    assert session.calls[1][2]["json"] == {"requests": [{"addSheet": {"properties": {"title": "名簿"}}}]}
    assert session.calls[-1][2]["json"]["requests"][0]["updateSheetProperties"]["properties"]["sheetId"] == 42


def test_error_status_raises() -> None:
    session = FakeSession([("GET", "/permissions", FakeResponse(403, {"error": "forbidden"}))])
    with pytest.raises(SheetsError) as e:
        GoogleSheetsClient(session, None).permissions("sid")  # type: ignore[arg-type]
    assert e.value.status == 403


def test_build_client_variants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert build_client(make_settings("sqlite://", sheets_spreadsheet_id="")) is None
    # 鍵ファイルが無い → None (起動は止めない)
    missing = make_settings("sqlite://", google_application_credentials=str(tmp_path / "none.json"))
    assert build_client(missing) is None

    class FakeCreds:
        service_account_email = "SA@proj.iam.gserviceaccount.com"

    monkeypatch.setattr(
        client_mod.service_account.Credentials, "from_service_account_file", lambda path, scopes: FakeCreds()
    )
    sa_client = build_client(make_settings("sqlite://"))
    assert sa_client is not None and sa_client.account_email() == "sa@proj.iam.gserviceaccount.com"
    oauth = make_settings(
        "sqlite://",
        google_application_credentials="",
        google_oauth_client_id="cid",
        google_oauth_client_secret="secret",
        google_oauth_refresh_token="rt",
    )
    oauth_client = build_client(oauth)
    assert oauth_client is not None and oauth_client.account_email() is None
