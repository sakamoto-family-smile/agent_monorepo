"""画面の HTML。保存済みの値も、いま貼られた値も出さない。"""

from __future__ import annotations

from html import escape

from .forms import Field
from .session import MEMBER_LABEL_INPUT, FormSession, Result

_STYLE = """
:root{color-scheme:light dark;--bg:#f3f5f2;--card:#fff;--ink:#1c2620;--sub:#5b6860;--line:#c9d1cb;
--accent:#1f6b47;--on-accent:#fff;--bad:#b3261e}
@media(prefers-color-scheme:dark){:root{--bg:#131815;--card:#1d2420;--ink:#e8eee9;--sub:#a2afa6;
--line:#3d4841;--accent:#7fd0a5;--on-accent:#0d2417;--bad:#ffb4ab}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:17px/1.6 -apple-system,"Hiragino Sans",sans-serif}
main{max-width:30rem;margin:0 auto;padding:1.5rem 1rem 3rem}
h1{font-size:1.5rem;line-height:1.3;margin:0}
.sub{color:var(--sub);font-size:.875rem;margin:.25rem 0}
.field{margin:1.75rem 0 0}
.head{display:flex;justify-content:space-between;gap:.75rem;align-items:baseline}
label{font-weight:600}
.state{font-size:.8125rem;color:var(--sub);white-space:nowrap}
.state.on{color:var(--accent);font-weight:600}
input{width:100%;font:inherit;padding:.75rem;margin-top:.375rem;color:var(--ink);background:var(--card);
border:1px solid var(--line);border-radius:.5rem}
input.secret{-webkit-text-security:disc}
input[aria-invalid]{border-color:var(--bad)}
.error{color:var(--bad);font-size:.9375rem;margin:.375rem 0 0}
.ok{color:var(--accent);font-size:.9375rem;margin:.375rem 0 0}
button,.link{display:block;width:100%;font:inherit;font-weight:600;text-align:center;padding:.875rem;
border-radius:.5rem;border:1px solid var(--accent);text-decoration:none}
button{background:var(--accent);color:var(--on-accent);margin-top:.75rem}
.link{color:var(--accent);margin-top:.75rem}
.field+.link{margin-top:2rem}
:focus-visible{outline:3px solid var(--accent);outline-offset:2px}
"""

_COUNTDOWN = """
const el=document.getElementById("left"),end=Date.now()+Number(el.dataset.seconds)*1000;
const tick=()=>{const s=Math.max(0,Math.round((end-Date.now())/1000));
el.textContent=s?`残り ${Math.floor(s/60)}:${String(s%60).padStart(2,"0")} で閉じます`:"時間切れで閉じました";
if(s)setTimeout(tick,1000)};tick();
document.querySelector("form").addEventListener("submit",e=>{
const b=e.target.querySelector("button");b.disabled=true;b.textContent="確認しています…"});
"""


def _document(title: str, body: str, nonce: str, script: str = "") -> str:
    tail = f'<script nonce="{nonce}">{script}</script>' if script else ""
    return (
        '<!doctype html><html lang="ja"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{escape(title)}</title><style nonce="{nonce}">{_STYLE}</style></head>'
        f"<body><main>{body}</main>{tail}</body></html>"
    )


def _input(name: str, *, secret: bool, invalid: bool, placeholder: str) -> str:
    return (
        f'<input id="{name}" name="{name}" type="text" placeholder="{escape(placeholder)}" autocomplete="off"'
        ' autocapitalize="off" autocorrect="off" spellcheck="false"'
        f'{" class=secret" if secret else ""}{" aria-invalid=true" if invalid else ""}'
        f' aria-describedby="{name}-note">'
    )


def _field(f: Field, is_filled: bool, result: Result) -> str:
    error, message = result.errors.get(f.name), result.messages.get(f.name)
    note = f'<p class="sub" id="{f.name}-note">場所: {escape(f.where)}</p>'
    if error:
        note += f'<p class="error" role="alert">{escape(error)}</p>'
    if message:
        note += f'<p class="ok">✓ {escape(message)}</p>'
    member = ""
    if f.has_member_label:
        member = (
            f'<div class="field"><label for="{MEMBER_LABEL_INPUT}">表示名</label>'
            + _input(MEMBER_LABEL_INPUT, secret=False, invalid=False, placeholder="例: 自分")
            + f'<p class="sub" id="{MEMBER_LABEL_INPUT}-note">省略できます</p></div>'
        )
    state = '<span class="state on">入力済み</span>' if is_filled else '<span class="state">未入力</span>'
    placeholder = "変えるときだけ貼り付け" if is_filled else "ここに貼り付け"
    return (
        f'<div class="field"><div class="head"><label for="{f.name}">{escape(f.label)}</label>{state}</div>'
        + _input(f.name, secret=True, invalid=bool(error), placeholder=placeholder)
        + note
        + "</div>"
        + member
    )


def render_form(session: FormSession, result: Result, seconds_left: int, nonce: str) -> str:
    filled = session.filled()
    fields = "".join(_field(f, filled[f.name], result) for f in session.fields)
    form = session.form
    links = "".join(
        f'<a class="link" href="{escape(link.url)}" target="_blank" rel="noopener noreferrer">{escape(link.label)}</a>'
        for link in dict.fromkeys(f.link for f in session.fields)
    )
    body = (
        f"<h1>{escape(form.title)}</h1>"
        f'<p class="sub" id="left" data-seconds="{seconds_left}"></p>'
        '<p class="sub">1 つずつ保存できます。空欄の項目は変わりません。</p>'
        f'<form method="post" autocomplete="off">{fields}{links}'
        "<button>保存する</button></form>"
    )
    return _document(form.title, body, nonce, _COUNTDOWN)


def render_done(session: FormSession, result: Result, nonce: str) -> str:
    items = "".join(
        f'<p class="ok">✓ {escape(f.label)}<br>{escape(result.messages.get(f.name, "入力済み"))}</p>'
        for f in session.fields
    )
    body = (
        f'<h1>保存しました</h1>{items}<p>このページは閉じて大丈夫です。続きはチャットで進めます。</p>'
    )
    return _document("保存しました", body, nonce)
