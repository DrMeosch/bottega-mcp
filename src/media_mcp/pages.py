"""What the web pages share (the gallery, the admin pages and the studio): the style, the headers every page
is sent with, the parts of a page as HTML, and what reads a page's address and forms.

Everything is made on the server. A stored text goes into a page only through `esc`.
"""

from __future__ import annotations

import base64
import hashlib
import html
import re
from decimal import Decimal
from urllib.parse import parse_qs, urlencode

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from .db import utc
from .jobs import Job
from .store import Kind, PinUsage, megabytes

# How many results one page lists.
PAGE_SIZE = 50

# How much of a prompt a gallery entry shows.
PROMPT_START_CHARS = 80

# The largest form body accepted (a form holds one token).
MAX_FORM_BYTES = 4096

RESULT_HANDLE = re.compile(r"(?:img|vid)_[0-9a-f]{10}")

EVERY_METHOD = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]

FORM_FIELD = "form"

STYLE = """
:root{color-scheme:light dark;--bg:#f4f5f7;--card:#fff;--text:#1c1f24;--muted:#5d6570;--line:#dde1e6;
--accent:#2c63d4;--on-accent:#fff;--danger:#c0362c;--pin:#9a6200;--ok:#1d7a3a}
@media (prefers-color-scheme:dark){:root{--bg:#111317;--card:#1b1e23;--text:#e7e9ec;--muted:#9aa2ad;
--line:#2d323a;--accent:#7ba5ff;--on-accent:#0d1626;--danger:#ff7b6f;--pin:#e3b14f;--ok:#5cc98a}}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--text);
font:15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif}
a{color:var(--accent)}
time{white-space:nowrap}
header{background:var(--card);border-bottom:1px solid var(--line)}
.bar{max-width:1200px;margin:0 auto;padding:12px 16px;display:flex;flex-wrap:wrap;gap:10px 16px;
align-items:center}
h1{font-size:18px;line-height:1.3;margin:0;flex:1 1 auto}
.back{text-decoration:none;font-weight:600}
nav.filters{display:flex;gap:6px}
nav.filters a{padding:5px 12px;border-radius:999px;border:1px solid var(--line);color:var(--muted);
text-decoration:none;font-size:14px}
nav.filters a[aria-current=page]{background:var(--accent);border-color:var(--accent);color:var(--on-accent)}
main{max-width:1200px;margin:0 auto;padding:16px}
.grid{list-style:none;margin:0;padding:0;display:grid;gap:12px;
grid-template-columns:repeat(auto-fill,minmax(150px,1fr))}
@media (min-width:600px){.grid{grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:16px}}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden;
display:flex;flex-direction:column;min-width:0}
.card>a{color:inherit;text-decoration:none;display:flex;flex-direction:column;flex:1 1 auto}
.card>a:hover .thumb img{opacity:.92}
.thumb{aspect-ratio:1/1;background:var(--line);display:flex;align-items:center;justify-content:center;
overflow:hidden;color:var(--muted)}
.thumb{position:relative}
.play{position:absolute;right:8px;bottom:8px;width:30px;height:30px;border-radius:50%;
background:rgba(0,0,0,.62);color:#fff;display:flex;align-items:center;justify-content:center}
.thumb .play svg{width:14px;height:14px}
.thumb img{width:100%;height:100%;object-fit:cover;display:block}
.thumb svg{width:44px;height:44px}
.thumb.gone svg{opacity:.45}
.meta{padding:8px 10px 10px;display:flex;flex-direction:column;gap:3px;min-width:0}
.prompt{margin:0;font-size:14px;overflow-wrap:anywhere}
.small{margin:0;font-size:12.5px;color:var(--muted);overflow-wrap:anywhere}
.badges{display:flex;flex-wrap:wrap;gap:4px;margin:0 0 2px}
.badge{display:inline-block;font-size:11.5px;font-weight:600;line-height:1.5;padding:0 7px;
border-radius:999px;border:1px solid currentColor;color:var(--muted)}
.badge.pin{color:var(--pin)}
.badge.deleted{color:var(--danger)}
.pager{display:flex;justify-content:space-between;gap:12px;margin:20px 0 4px}
.empty{color:var(--muted);text-align:center;padding:48px 16px}
.button,button{display:inline-flex;align-items:center;justify-content:center;min-height:38px;
padding:7px 16px;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--text);
font:inherit;font-weight:600;text-decoration:none;cursor:pointer}
.button.primary,button.primary{background:var(--accent);border-color:var(--accent);color:var(--on-accent)}
.button.danger,button.danger{color:var(--danger);border-color:var(--danger)}
button.danger.solid{background:var(--danger);color:var(--card)}
.media{background:#000;border-radius:10px;overflow:hidden;display:flex;justify-content:center}
.media img,.media video{display:block;max-width:100%;max-height:78vh;width:auto;height:auto}
.media.gone{background:var(--card);border:1px solid var(--line);color:var(--muted);padding:40px 16px;
text-align:center}
.actions{display:flex;flex-wrap:wrap;gap:8px;margin:14px 0}
.actions form{margin:0}
dl{display:grid;grid-template-columns:max-content 1fr;gap:6px 16px;margin:8px 0 0;
background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
dt{color:var(--muted)}
dd{margin:0;overflow-wrap:anywhere;white-space:pre-wrap}
.notice{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:20px 16px;
max-width:640px;margin:24px auto}
.notice h2{margin:0 0 8px;font-size:18px}
.notice p{margin:0 0 12px}
.notice>:last-child{margin-bottom:0}
.confirm .thumb{width:160px;border-radius:8px;margin:0 0 14px}
@media (max-width:480px){dl{grid-template-columns:1fr;gap:2px}dd{margin-bottom:8px}}
nav.top{background:var(--card);border-bottom:1px solid var(--line)}
nav.top .bar{padding:8px 16px;gap:6px 16px}
nav.top a{text-decoration:none;font-weight:600}
nav.top form{margin:0}
nav.top .links{display:flex;gap:16px;order:1;flex-basis:100%}
@media (min-width:600px){nav.top .links{order:0;flex-basis:auto}}
nav.top button{min-height:32px;padding:4px 12px}
.brand{font-weight:700;margin-right:auto}
h2{font-size:16px;margin:22px 0 8px}
nav.filters{flex-wrap:wrap;align-items:center}
nav.filters span{color:var(--muted);font-size:13px;margin-right:2px}
.choices{display:flex;flex-wrap:wrap;gap:8px 24px;margin:0 0 10px}
label{display:flex;flex-direction:column;gap:4px;font-size:13px;color:var(--muted)}
input,select{font:inherit;font-size:16px;color:var(--text);background:var(--bg);border:1px solid var(--line);
border-radius:8px;min-height:38px;padding:6px 10px;width:100%;min-width:0}
form.filter{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px 12px;
align-items:end;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px;
margin:0 0 16px}
.go{display:flex;gap:8px}
.rows{list-style:none;margin:0;padding:0;background:var(--card);border:1px solid var(--line);
border-radius:10px;overflow:hidden}
.rows li+li{border-top:1px solid var(--line)}
.rows a{display:flex;flex-direction:column;gap:3px;padding:10px 14px;color:inherit;text-decoration:none}
.rows a:hover{background:var(--bg)}
.line{display:flex;flex-wrap:wrap;gap:4px 12px;align-items:center;min-width:0}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:13px;overflow-wrap:anywhere}
.who{color:var(--text);font-weight:600}
.badge.running{color:var(--accent)}
.badge.succeeded{color:var(--ok)}
.badge.failed{color:var(--danger)}
pre{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px;margin:0;
font-size:13px;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere}
.table{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:10px}
table{border-collapse:collapse;width:100%;font-size:14px}
th,td{padding:7px 12px;text-align:left;border-top:1px solid var(--line);white-space:nowrap}
thead th{border-top:0;color:var(--muted);font-weight:600}
tbody th{font-weight:600}
.num{text-align:right;font-variant-numeric:tabular-nums}
tr.sub td:first-child{padding-left:26px;color:var(--muted);white-space:normal;overflow-wrap:anywhere;
min-width:120px}
.signin form{display:flex;flex-direction:column;gap:12px}
.error{color:var(--danger);font-weight:600}
.pins{margin:0 0 14px}
.alert{margin:14px 0 0}
"""

STYLE_HASH = base64.b64encode(hashlib.sha256(STYLE.encode()).digest()).decode()

CONTENT_SECURITY_POLICY = (
    "default-src 'none'; img-src 'self'; media-src 'self'; "
    f"style-src 'sha256-{STYLE_HASH}'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
)

# Every response of the gallery: the token is in the address, so nothing may send it on as a referrer or
# keep it in a shared cache.
COMMON_HEADERS = {
    "Cache-Control": "private, no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}

PAGE_HEADERS = {
    **COMMON_HEADERS,
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Frame-Options": "DENY",
}

IMAGE_ICON = (
    '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.6" '
    'stroke-linejoin="round"><rect x="3" y="4" width="18" height="16" rx="2.5"/>'
    '<circle cx="9" cy="9.5" r="1.8"/><path d="M3.5 18l5.5-5.5 4 4 2.5-2.5 5 5"/></svg>'
)

VIDEO_ICON = (
    '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.6" '
    'stroke-linejoin="round"><rect x="2.5" y="5" width="19" height="14" rx="2.5"/>'
    '<path d="M10 9.2v5.6l4.8-2.8z" fill="currentColor"/></svg>'
)

PLAY_MARKER = (
    '<span class="play"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 4.5v15l12-7.5z" '
    'fill="currentColor"/></svg></span>'
)


def page_of[T](
    rows: list[T], *, before: object, after: object, size: int | None = None
) -> tuple[list[T], bool, bool]:
    """One page of a list fetched with `size` (PAGE_SIZE) + 1 rows: the rows, and whether there are newer
    and older ones. `after` (the page before) fetches oldest first; the rows come back newest first either
    way."""
    size = PAGE_SIZE if size is None else size
    if after:
        newer, older = len(rows) > size, True
        rows = rows[-size:]
    else:
        newer, older = before is not None, len(rows) > size
        rows = rows[:size]
    if not rows:
        newer = older = False
    return rows, newer, older


def pins_html(usage: PinUsage) -> str:
    """What pins take against the pin limit, which every user shares; with `usage.own`, also the user's."""
    if usage.own is None:
        text = f"Pinned {megabytes(usage.pinned)} of {megabytes(usage.limit)}, the limit of all users' pins."
    else:
        text = (
            f"Pinned {megabytes(usage.pinned)} of {megabytes(usage.limit)}, a limit all users share "
            f"(yours: {megabytes(usage.own)})."
        )
    if usage.over:
        text = (
            f'{esc(text)} <span class="error">Over the limit: new pins are refused until pinned results are '
            "unpinned or deleted.</span>"
        )
    else:
        text = esc(text)
    return f'<p class="small pins">{text}</p>'


def pager_html(*, newer: str | None, older: str | None) -> str:
    """The links to the newer and the older page (their queries), when there are such pages."""
    if newer is None and older is None:
        return ""
    newer_link = (
        f'<a class="button" href="./{esc(newer)}">Newer</a>' if newer is not None else "<span></span>"
    )
    older_link = (
        f'<a class="button" href="./{esc(older)}">Older</a>' if older is not None else "<span></span>"
    )
    return f'<nav class="pager" aria-label="Pages">{newer_link}{older_link}</nav>'


async def form_body(request: Request) -> dict[str, list[str]] | None:
    """The fields of an urlencoded form body, or None when it is too large or not a form."""
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/x-www-form-urlencoded":
        return None
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_FORM_BYTES:
            return None
    try:
        return parse_qs(body.decode("ascii"), max_num_fields=8)
    except ValueError:
        return None


def kind_or_none(value: str | None) -> Kind | None:
    if value == "image":
        return "image"
    return "video" if value == "video" else None


def handle_or_none(value: str | None) -> str | None:
    return value if value and RESULT_HANDLE.fullmatch(value) else None


def query(**values: str | None) -> str:
    present = {name: value for name, value in values.items() if value}
    return "?" + urlencode(present) if present else ""


def prompt_start(prompt: str | None) -> str:
    if not prompt:
        return ""
    prompt = " ".join(prompt.split())
    if len(prompt) <= PROMPT_START_CHARS:
        return prompt
    return prompt[: PROMPT_START_CHARS - 3].rstrip() + "..."


def moment(value: float | None) -> str:
    """A time as HTML, kept on one line."""
    if value is None:
        return ""
    at = utc(value)
    return f'<time datetime="{at.isoformat()}">{at.strftime("%Y-%m-%d %H:%M UTC")}</time>'


def plain_cost(cost: Decimal) -> str:
    """The cost as the gateway reported it, without trailing zeros."""
    return f"{cost.normalize():f}"


def esc(text: str) -> str:
    return html.escape(text, quote=True)


def page_header(title: str, *, back: str, back_label: str) -> str:
    return (
        f'<header><div class="bar"><a class="back" href="{back}">&larr; {back_label}</a>'
        f"<h1>{esc(title)}</h1></div></header>"
    )


def document(title: str, body: str) -> str:
    return (
        '<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="referrer" content="no-referrer"><meta name="robots" content="noindex, nofollow">'
        f"<title>{esc(title)}</title><style>{STYLE}</style></head><body>{body}</body></html>\n"
    )


def page_response(document: str, *, status: int = 200) -> Response:
    return HTMLResponse(document, status_code=status, headers=PAGE_HEADERS)


def notice_page(status: int, title: str, text: str) -> Response:
    body = f'<main><div class="notice"><h2>{esc(title)}</h2><p>{esc(text)}</p></div></main>'
    return page_response(document(title, body), status=status)


def unavailable_page() -> Response:
    return notice_page(503, "Try again in a minute", "The media server cannot read its database right now.")


def redirect(location: str) -> Response:
    """A redirect to a relative address, so that it works behind a proxy that serves this under a path."""
    return Response(status_code=303, headers={"Location": location})


def job_not_found() -> Response:
    return notice_page(404, "Not found", "There is no such job.")


def state_badge(state: str) -> str:
    return f'<span class="badge {esc(state)}">{esc(state)}</span>'


def job_duration(job: Job, now: float) -> str:
    if job.started_at is None:
        return "-"
    end = job.finished_at if job.finished_at is not None else now
    seconds = max(0.0, end - job.started_at)
    text = f"{seconds:.1f} s" if seconds < 60 else f"{int(seconds // 60)} min {int(seconds % 60)} s"
    return text if job.finished_at is not None else f"{text} so far"


def job_line(job: Job, now: float, *, prefix: str = "") -> str:
    prompt = job.arguments.get("prompt") if isinstance(job.arguments.get("prompt"), str) else None
    start = prompt_start(prompt)
    return (
        f'<li><a href="{prefix}{job.id}"><span class="line">{state_badge(job.state)}'
        f'<span class="mono">{esc(job.id)}</span></span>'
        + (f'<span class="line prompt">{esc(start)}</span>' if start else "")
        + f'<span class="line small"><span class="who">{esc(job.user_id)}</span><span>{esc(job.tool)}</span>'
        f"<span>{moment(job.created_at)}</span><span>{job_duration(job, now)}</span></span></a></li>"
    )
