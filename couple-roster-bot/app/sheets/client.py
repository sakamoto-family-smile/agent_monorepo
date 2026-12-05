"""Google スプレッドシート / ドライブの呼び出し (REST を直接呼ぶ。google-api-python-client は使わない)。

認証はサービスアカウントの鍵ファイルか、ユーザーの OAuth (refresh token) のどちらか (PROPOSAL-0021 §3.3)。
スコープは「スプレッドシートの読み書き」と「ドライブのメタデータの読み取り (共有先の確認)」だけ。
テストは ``SheetsClient`` を満たす偽物を使う。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import quote

from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import credentials as user_credentials
from google.oauth2 import service_account

from app.config import Settings

logger = logging.getLogger(__name__)

SCOPES = (
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.metadata.readonly",
)
SHEETS_API = "https://sheets.googleapis.com/v4/spreadsheets"
DRIVE_API = "https://www.googleapis.com/drive/v3/files"
TOKEN_URI = "https://oauth2.googleapis.com/token"
TIMEOUT_SECONDS = 30
# id / version 列の保護 (警告だけ) の目印。書き出しのたびに付け直す
PROTECTION_MARK = "couple-roster-bot: id/version"
META_BG = {"red": 0.93, "green": 0.93, "blue": 0.93}
META_FG = {"red": 0.45, "green": 0.45, "blue": 0.45}


class SheetsError(Exception):
    """Google の API がエラーを返した (権限なし・見つからないなど)。"""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"Google API {status}: {detail}")
        self.status = status


@dataclass(frozen=True)
class Permission:
    type: str  # user | group | domain | anyone
    role: str
    email: str | None


class SheetsClient(Protocol):
    def account_email(self) -> str | None:
        """サービスアカウントのアドレス (OAuth のときは None)。"""

    def permissions(self, spreadsheet_id: str) -> list[Permission]: ...

    def read(self, spreadsheet_id: str, sheet: str) -> list[list[str]]:
        """シートの中身 (表示どおりの文字列)。シートが無ければ空。"""

    def replace(self, spreadsheet_id: str, sheet: str, rows: list[list[Any]], meta_columns: tuple[int, int]) -> None:
        """シートを丸ごと書き換える (無ければ作る)。meta_columns は [開始, 終了) の列番号 (0 始まり)。"""


def _a1(sheet: str, cells: str = "") -> str:
    name = "'" + sheet.replace("'", "''") + "'"
    return f"{name}!{cells}" if cells else name


class GoogleSheetsClient:
    def __init__(self, session: AuthorizedSession, account_email: str | None) -> None:
        self._session = session
        self._email = account_email

    def account_email(self) -> str | None:
        return self._email

    def _call(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        res = self._session.request(method, url, timeout=TIMEOUT_SECONDS, **kwargs)
        if res.status_code >= 400:
            raise SheetsError(res.status_code, res.text[:200])
        return res.json() if res.content else {}

    def permissions(self, spreadsheet_id: str) -> list[Permission]:
        data = self._call(
            "GET",
            f"{DRIVE_API}/{spreadsheet_id}/permissions",
            params={"fields": "permissions(type,role,emailAddress)", "supportsAllDrives": "true"},
        )
        return [
            Permission(type=p.get("type", ""), role=p.get("role", ""), email=(p.get("emailAddress") or "").lower() or None)
            for p in data.get("permissions", [])
        ]

    def _sheet_meta(self, spreadsheet_id: str, sheet: str) -> tuple[int | None, list[int]]:
        data = self._call(
            "GET",
            f"{SHEETS_API}/{spreadsheet_id}",
            params={"fields": "sheets(properties(sheetId,title),protectedRanges(protectedRangeId,description))"},
        )
        for s in data.get("sheets", []):
            if s["properties"]["title"] == sheet:
                marks = [
                    p["protectedRangeId"] for p in s.get("protectedRanges", []) if p.get("description") == PROTECTION_MARK
                ]
                return s["properties"]["sheetId"], marks
        return None, []

    def read(self, spreadsheet_id: str, sheet: str) -> list[list[str]]:
        sheet_id, _ = self._sheet_meta(spreadsheet_id, sheet)
        if sheet_id is None:
            return []
        data = self._call(
            "GET",
            f"{SHEETS_API}/{spreadsheet_id}/values/{quote(_a1(sheet), safe='')}",
            params={"valueRenderOption": "FORMATTED_VALUE"},
        )
        return [[str(c) for c in row] for row in data.get("values", [])]

    def _batch(self, spreadsheet_id: str, requests: list[dict[str, Any]]) -> dict[str, Any]:
        return self._call("POST", f"{SHEETS_API}/{spreadsheet_id}:batchUpdate", json={"requests": requests})

    def replace(self, spreadsheet_id: str, sheet: str, rows: list[list[Any]], meta_columns: tuple[int, int]) -> None:
        sheet_id, marks = self._sheet_meta(spreadsheet_id, sheet)
        if sheet_id is None:
            reply = self._batch(spreadsheet_id, [{"addSheet": {"properties": {"title": sheet}}}])
            sheet_id = reply["replies"][0]["addSheet"]["properties"]["sheetId"]
        rng = quote(_a1(sheet), safe="")
        self._call("POST", f"{SHEETS_API}/{spreadsheet_id}/values/{rng}:clear", json={})
        # RAW: 「=」で始まる値も式として解釈させない (数式の埋め込みを防ぐ)
        self._call(
            "PUT",
            f"{SHEETS_API}/{spreadsheet_id}/values/{quote(_a1(sheet, 'A1'), safe='')}",
            params={"valueInputOption": "RAW"},
            json={"values": rows},
        )
        self._batch(spreadsheet_id, _format_requests(sheet_id, marks, len(rows), meta_columns))


def _format_requests(sheet_id: int, old_marks: list[int], n_rows: int, meta: tuple[int, int]) -> list[dict[str, Any]]:
    meta_range = {
        "sheetId": sheet_id,
        "startRowIndex": 0,
        "endRowIndex": max(n_rows, 1),
        "startColumnIndex": meta[0],
        "endColumnIndex": meta[1],
    }
    return [
        *({"deleteProtectedRange": {"protectedRangeId": pid}} for pid in old_marks),
        {
            "updateSheetProperties": {
                "properties": {"sheetId": sheet_id, "gridProperties": {"frozenRowCount": 1}},
                "fields": "gridProperties.frozenRowCount",
            }
        },
        {
            "repeatCell": {
                "range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 1},
                "cell": {"userEnteredFormat": {"textFormat": {"bold": True}}},
                "fields": "userEnteredFormat.textFormat.bold",
            }
        },
        {
            "repeatCell": {
                "range": meta_range,
                "cell": {"userEnteredFormat": {"backgroundColor": META_BG, "textFormat": {"foregroundColor": META_FG}}},
                "fields": "userEnteredFormat(backgroundColor,textFormat.foregroundColor)",
            }
        },
        {"addProtectedRange": {"protectedRange": {"range": meta_range, "description": PROTECTION_MARK, "warningOnly": True}}},
    ]


def build_client(settings: Settings) -> SheetsClient | None:
    """設定から本物のクライアントを作る。未設定・鍵が読めないときは None (書き出しは設定方法を返す)。"""
    if not settings.sheets_configured:
        return None
    try:
        if settings.google_application_credentials:
            creds = service_account.Credentials.from_service_account_file(
                settings.google_application_credentials, scopes=list(SCOPES)
            )
            email: str | None = creds.service_account_email.lower()
        else:
            creds = user_credentials.Credentials(
                token=None,
                refresh_token=settings.google_oauth_refresh_token,
                client_id=settings.google_oauth_client_id,
                client_secret=settings.google_oauth_client_secret,
                token_uri=TOKEN_URI,
                scopes=list(SCOPES),
            )
            email = None
    except (OSError, ValueError) as e:
        logger.error("Google の認証情報を読めませんでした: %s", type(e).__name__)
        return None
    return GoogleSheetsClient(AuthorizedSession(creds), email)
