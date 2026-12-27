from __future__ import annotations

import http.client
import io
import json
import re
import stat
import tempfile
import threading
import unittest
import urllib.error
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

from secret_form import line_api
from secret_form.envfile import create_from_example, read_values, write_values
from secret_form.forms import FORMS, REPO_ROOT, merge_member, select_fields
from secret_form.line_api import CheckError
from secret_form.page import render_form
from secret_form.server import MAX_BODY_BYTES, FormServer
from secret_form.session import MEMBER_LABEL_INPUT, FormSession, Result
from secret_form.tailnet import TailnetError, parse_status

SECRET = "0a" * 16
TOKEN = "x" * 170
USER = "U" + "a1" * 16
OTHER = "U" + "b2" * 16
OWNER = "me@example.com"
ENV = "# LINE\nLINE_CHANNEL_SECRET=\nLINE_CHANNEL_ACCESS_TOKEN=\nALLOWED_LINE_USER_IDS=\nBACKUP_ENABLED=true\n"
CLAUDE_TOKEN = "sk-ant-oat01-" + "Ab_-" * 24
ALL = {
    "LINE_CHANNEL_SECRET": SECRET,
    "LINE_CHANNEL_ACCESS_TOKEN": TOKEN,
    "ALLOWED_LINE_USER_IDS": USER,
    "CLAUDE_CODE_OAUTH_TOKEN": CLAUDE_TOKEN,
}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.env = Path(tmp.name) / "local.env"
        self.env.write_text(ENV, encoding="utf-8")
        self.token_check = mock.Mock(return_value="LINE に接続できました (アカウント名: 家計)")

    def session(self, only=None, name="household") -> FormSession:
        form = FORMS[name]
        fields = tuple(
            replace(f, check=self.token_check) if f.check else f for f in select_fields(form, only)
        )
        return FormSession(form, fields, self.env)


class EnvFileTest(Base):
    def test_replaces_only_the_given_lines_and_appends_missing_ones(self):
        write_values(self.env, {"LINE_CHANNEL_SECRET": "x", "NEW": "y"})
        self.assertEqual(
            self.env.read_text(encoding="utf-8"),
            ENV.replace("LINE_CHANNEL_SECRET=", "LINE_CHANNEL_SECRET=x") + "NEW=y\n",
        )
        self.assertEqual(stat.S_IMODE(self.env.stat().st_mode), 0o600)
        self.assertEqual([p.name for p in self.env.parent.iterdir()], ["local.env"])

    def test_rejects_newlines(self):
        with self.assertRaises(ValueError):
            write_values(self.env, {"A": "x\nB=y"})
        self.assertEqual(self.env.read_text(encoding="utf-8"), ENV)


    def test_creates_the_file_from_the_example_only_once(self):
        path = self.env.with_name("new.env")
        create_from_example(path)
        self.assertFalse(path.exists())
        path.with_name("new.env.example").write_text("A=\n", encoding="utf-8")
        create_from_example(path)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        write_values(path, {"A": "x"})
        create_from_example(path)
        self.assertEqual(read_values(path), {"A": "x"})


class FormsTest(unittest.TestCase):
    def test_every_field_exists_in_the_agents_example(self):
        for name, form in FORMS.items():
            example = read_values(REPO_ROOT / f"{form.env_file}.example")
            for f in form.fields:
                self.assertIn(f.name, example, name)

    def test_patterns_reject_characters_that_break_the_env_format(self):
        for form in FORMS.values():
            for f in form.fields:
                for char in "\n $\"'`#\\,":
                    self.assertIsNone(re.search(f"^(?:{f.pattern})$", "a" * 40 + char + "a" * 100), f.name)

    def test_select_fields_rejects_unregistered_names(self):
        with self.assertRaises(ValueError):
            select_fields(FORMS["household"], ["DB_URL"])

    def test_merge_member(self):
        self.assertEqual(merge_member("", USER, "自分"), f"{USER}:自分")
        self.assertEqual(merge_member(f"{USER}:自分", OTHER, ""), f"{USER}:自分,{OTHER}")
        self.assertEqual(merge_member(f"{USER}:a,{OTHER}:b", USER, "c"), f"{USER}:c,{OTHER}:b")
        self.assertEqual(merge_member(f"{USER}:a", USER, ""), f"{USER}:a")


class SessionTest(Base):
    def test_saves_all_fields(self):
        session = self.session()
        result = session.submit({**ALL, MEMBER_LABEL_INPUT: "自分"})
        self.assertEqual(result.errors, {})
        self.assertEqual(
            read_values(self.env),
            {**ALL, "ALLOWED_LINE_USER_IDS": f"{USER}:自分", "BACKUP_ENABLED": "true"},
        )
        self.assertTrue(session.is_complete())

    def test_saves_valid_fields_and_keeps_the_rest(self):
        session = self.session()
        result = session.submit({**ALL, "ALLOWED_LINE_USER_IDS": "@my-line-id"})
        self.assertEqual(list(result.errors), ["ALLOWED_LINE_USER_IDS"])
        self.assertEqual(read_values(self.env)["LINE_CHANNEL_SECRET"], SECRET)
        self.assertEqual(read_values(self.env)["ALLOWED_LINE_USER_IDS"], "")
        self.assertFalse(session.is_complete())

    def test_does_not_save_a_token_line_refuses(self):
        self.token_check.side_effect = CheckError("だめ")
        result = self.session().submit(ALL)
        self.assertEqual(result.errors, {"LINE_CHANNEL_ACCESS_TOKEN": "だめ"})
        self.assertEqual(read_values(self.env)["LINE_CHANNEL_ACCESS_TOKEN"], "")

    def test_ignores_fields_that_are_not_shown(self):
        session = self.session(["LINE_CHANNEL_ACCESS_TOKEN"])
        session.submit({**ALL, "BACKUP_ENABLED": "false"})
        values = read_values(self.env)
        self.assertEqual((values["LINE_CHANNEL_SECRET"], values["BACKUP_ENABLED"]), ("", "true"))
        self.assertTrue(session.is_complete())

    def test_filled_fields_alone_do_not_complete(self):
        write_values(self.env, ALL)
        session = self.session()
        self.assertFalse(session.is_complete())
        session.submit({})
        self.assertFalse(session.is_complete())

    def test_rejects_labels_that_break_the_env_format(self):
        for label in ("a,b", "a:b", "a#b", "$HOME", "a b", 'a"', "x" * 21):
            result = self.session().submit({"ALLOWED_LINE_USER_IDS": USER, MEMBER_LABEL_INPUT: label})
            self.assertIn("ALLOWED_LINE_USER_IDS", result.errors, label)

    def test_adds_ids_without_labels_where_the_agent_cannot_read_them(self):
        self.env.write_text(f"ALLOWED_USER_IDS={OTHER}\n", encoding="utf-8")
        session = self.session(["ALLOWED_USER_IDS"], name="golf-notes")
        session.submit({"ALLOWED_USER_IDS": USER, MEMBER_LABEL_INPUT: "自分"})
        self.assertEqual(read_values(self.env)["ALLOWED_USER_IDS"], f"{OTHER},{USER}")
        self.assertNotIn(MEMBER_LABEL_INPUT, render_form(session, Result(), 60, "n"))

    def test_shows_each_link_once(self):
        page = render_form(self.session(name="stock"), Result(), 60, "n")
        self.assertEqual(page.count('class="link"'), 3)

    def test_label_without_user_id_is_an_error(self):
        self.assertTrue(self.session().submit({MEMBER_LABEL_INPUT: "自分"}).errors)


class ServerTest(Base):
    def start(self, ttl=60) -> FormServer:
        server = FormServer(self.session(), owner=OWNER, ttl_seconds=ttl)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def request(self, server, method="GET", path=None, data=None, user=OWNER):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        self.addCleanup(conn.close)
        headers = {"Tailscale-User-Login": user} if user else {}
        out = io.StringIO()
        with redirect_stdout(out):
            conn.request(method, path or server.path, urlencode(data) if data else None, headers)
            res = conn.getresponse()
            body = res.read().decode()
        return res, body, out.getvalue()

    def test_requires_both_the_owner_and_the_url_token(self):
        server = self.start()
        self.assertEqual(self.request(server)[0].status, 200)
        self.assertEqual(self.request(server, user=None)[0].status, 404)
        self.assertEqual(self.request(server, user="other@example.com")[0].status, 404)
        self.assertEqual(self.request(server, path="/")[0].status, 404)
        self.assertEqual(self.request(server, "POST", "/x", ALL)[0].status, 404)
        self.assertEqual(read_values(self.env)["LINE_CHANNEL_SECRET"], "")

    def test_never_shows_values(self):
        server = self.start()
        data = {**ALL, "ALLOWED_LINE_USER_IDS": "bad-user-id"}
        _, posted, log = self.request(server, "POST", data=data)
        _, reopened, _ = self.request(server)
        for value in (SECRET, TOKEN, "bad-user-id", server.path_token):
            self.assertNotIn(value, posted + reopened + log)
        self.assertIn("入力済み", reopened)

    def test_closes_after_everything_is_saved(self):
        server = self.start()
        res, body, _ = self.request(server, "POST", data=ALL)
        self.assertEqual(res.status, 200)
        self.assertIn("閉じて大丈夫", body)
        self.assertEqual(self.request(server)[0].status, 404)

    def test_closes_after_the_deadline(self):
        self.assertEqual(self.request(self.start(ttl=0))[0].status, 404)

    def test_rejects_large_bodies(self):
        server = self.start()
        res, _, _ = self.request(server, "POST", data={"x": "a" * MAX_BODY_BYTES})
        self.assertEqual(res.status, 400)

    def test_escapes_the_account_name(self):
        self.token_check.return_value = "<script>x</script>"
        _, body, _ = self.request(self.start(), "POST", data={"LINE_CHANNEL_ACCESS_TOKEN": TOKEN})
        self.assertNotIn("<script>x", body)

    def test_page_cannot_be_cached_or_framed(self):
        res, _, _ = self.request(self.start())
        self.assertEqual(res.headers["Cache-Control"], "no-store")
        self.assertIn("frame-ancestors 'none'", res.headers["Content-Security-Policy"])


class LineApiTest(unittest.TestCase):
    def test_returns_the_account_name(self):
        with mock.patch.object(line_api.urllib.request, "urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value = io.BytesIO(b'{"displayName": "bot"}')
            self.assertIn("bot", line_api.check_access_token(TOKEN))

    def test_errors_do_not_contain_the_token(self):
        failures = [
            urllib.error.HTTPError(line_api.BOT_INFO_URL, 401, "", {}, None),
            urllib.error.HTTPError(line_api.BOT_INFO_URL, 500, "", {}, None),
            urllib.error.URLError("down"),
            [io.BytesIO(b"[]")],
        ]
        for failure in failures:
            with mock.patch.object(line_api.urllib.request, "urlopen", side_effect=failure):
                with self.assertRaises(CheckError) as caught:
                    line_api.check_access_token(TOKEN)
            self.assertNotIn(TOKEN, str(caught.exception))


class TailnetTest(unittest.TestCase):
    STATUS = {
        "BackendState": "Running",
        "Self": {"UserID": 1, "DNSName": "mac.example.ts.net."},
        "User": {"1": {"LoginName": OWNER}},
    }

    def test_reads_host_and_owner(self):
        node = parse_status(json.dumps(self.STATUS))
        self.assertEqual((node.host, node.owner), ("mac.example.ts.net", OWNER))

    def test_stops_when_disconnected_or_owner_is_unknown(self):
        for broken in ({"BackendState": "Stopped"}, {"User": {}}):
            with self.assertRaises(TailnetError):
                parse_status(json.dumps({**self.STATUS, **broken}))


if __name__ == "__main__":
    unittest.main()
