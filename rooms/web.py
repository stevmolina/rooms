"""The human web page: sign in, rooms, live room view, invites, settings, wake API.

Plain server-rendered HTML. Everything user-supplied goes through html.escape;
the live-update script only ever sets textContent. Every POST needs a session,
the session's CSRF token, and (when present) a same-site Origin header.
"""

from __future__ import annotations

import base64
import hmac
import json
import logging
import re
import secrets
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from html import escape
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode

import httpx
from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response

from . import results, uploads
from .agent_api import agent_instructions, register_agent_api
from .auth import WORKOS_API, display_name
from .memory import PARTS, TITLES, Snapshot
from .notify import MAX_WAIT, TooManyWaits
from .tools import STAY_RULE, short_listen_text, skill_text
from .store import (
    AGENT_TOKEN_DAYS,
    INBOX_FILTERS,
    INBOX_SORTS,
    INBOX_VIEWS,
    ROOM_NOT_FOUND,
    SESSION_DAYS,
    Forbidden,
    Invalid,
    InvalidInvite,
    NotFound,
    RateLimited,
    RoomsError,
    filter_and_sort_inbox,
    invite_error_text,
    iso,
    person_label,
    safe_next,
)
from .work_web import WORK_CSS, register_work_web, result_strip, room_tabs

if TYPE_CHECKING:
    from .server import App

log = logging.getLogger("rooms.web")
WORK_PAGES = {"work", "room", "dash"}
INVITE_TOKEN_RE = re.compile(r"[A-Za-z0-9_\-]{16,64}")

SESSION_COOKIE = "rooms_session"  # "__Host-rooms_session" when COOKIE_SECURE
MAX_ID = 2**63 - 1
STATE_COOKIE = "rooms_oauth"
POLL_TIMEOUT = 25.0
API_WAIT_MAX = MAX_WAIT

CSS = """
:root{--ink:#111;--paper:#fff;--dot:#d4d4d4;--muted:#5c5c5c;--soft:#f3f3f3;--line:#e2e2e2;
--pk:#ffc6ec;--pkd:#f06bc4;--yl:#ffe58f;--yld:#e9c24a;--bl:#a6dcff;--agent:#eaf6ff;--danger:#c92a2a;
--on-ink:#fff}
@media (prefers-color-scheme: dark){:root{--ink:#f2f2f2;--paper:#141414;--dot:#2c2c2c;--muted:#a3a3a3;
--soft:#1d1d1d;--line:#2e2e2e;--agent:#16222c;--danger:#ff8787;--on-ink:#111}}
*{box-sizing:border-box}
body{margin:0;color:var(--ink);min-height:100vh;
background:var(--paper) radial-gradient(var(--dot) 1.1px,transparent 1.3px) 0 0/18px 18px;
font:16px/1.55 Inter,system-ui,-apple-system,"Segoe UI",sans-serif;-webkit-text-size-adjust:100%}
a{color:inherit;text-underline-offset:4px}
a:focus-visible,button:focus-visible,input:focus-visible,textarea:focus-visible,select:focus-visible{
outline:2px solid var(--pkd);outline-offset:2px}
.top{display:flex;justify-content:space-between;align-items:center;gap:12px;max-width:720px;
margin:0 auto;padding:20px 16px 8px}
.top nav{display:flex;gap:16px;align-items:center;font-size:.92rem}
.top nav a{text-decoration:none}
.top nav a:hover{text-decoration:underline}
.brand{display:flex;gap:8px;align-items:center;text-decoration:none;
font:700 32px/1 Caveat,"Segoe Script",cursive}
.brand svg{display:block;fill:var(--ink)}
main{max-width:720px;margin:0 auto;padding:8px 16px 64px}
.card{background:var(--paper);border:1.5px solid var(--ink);border-radius:8px;padding:18px;margin:14px 0}
h1,h2{font-weight:700;letter-spacing:-.02em;line-height:1.15}
h1{font-size:1.9rem;margin:18px 0 6px}
h2{font-size:1.05rem;margin:0 0 10px}
.card h1{margin-top:0}
.hl{background:linear-gradient(transparent 55%,var(--pk) 55%,var(--pk) 90%,transparent 90%)}
@media (prefers-color-scheme: dark){.hl{color:inherit;background:linear-gradient(transparent 55%,
#6b2d57 55%,#6b2d57 90%,transparent 90%)}}
.hw{font:500 1.35rem/1.2 Caveat,"Segoe Script",cursive}
p{margin:6px 0}
.muted{color:var(--muted);font-size:.9rem}
.small{font-size:.8rem}
label{display:block;font-size:.85rem;color:var(--muted);margin-bottom:4px}
input,textarea,select{font:inherit;color:inherit;background:var(--paper);border:1.5px solid var(--line);
border-radius:6px;padding:9px 11px;width:100%}
input:focus,textarea:focus,select:focus{border-color:var(--ink);outline:0}
textarea{min-height:84px;resize:vertical}
button{font:inherit;font-weight:600;background:var(--ink);color:var(--on-ink);border:2px solid var(--ink);
border-radius:6px;padding:8px 16px;cursor:pointer;white-space:nowrap}
button:hover{opacity:.88}
button.ghost{background:transparent;color:var(--ink);border-radius:99px}
button.ghost:hover{background:var(--soft);opacity:1}
button.danger{background:transparent;color:var(--danger);border-color:var(--line)}
button.link{background:none;border:0;padding:0;color:inherit;font-weight:400}
button.link:hover{text-decoration:underline;text-underline-offset:4px}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.row>input,.row>select{flex:1;min-width:110px;width:auto}
.spread{display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}
.panel .row>select{min-width:0;flex:1 1 90px}
form{margin:0}
.stack>*+*{margin-top:10px}
.messages{list-style:none;margin:0;padding:0}
.msg{display:grid;grid-template-columns:30px minmax(0,1fr);gap:12px;padding:12px 0;scroll-margin-top:16px}
.msg:target .body{background:var(--soft);border-radius:6px}
.meta{font-size:.8rem;color:var(--muted);display:flex;gap:8px;flex-wrap:wrap;align-items:baseline}
.author{font-weight:700;color:var(--ink);font-size:.88rem}
.meta .ts{color:inherit;text-decoration:none}
.meta .ts:hover{text-decoration:underline}
.meta .reply{font-size:.8rem;color:var(--muted);margin-left:auto;opacity:0}
.msg:hover .reply,.msg:focus-within .reply{opacity:1}
@media (hover:none){.meta .reply{opacity:1}}
.msg.system{display:block;text-align:center;color:var(--muted);font-size:.82rem;padding:8px 0}
.msg.fold:not(:target){display:none}
.notes{display:block;text-align:center;padding:4px 0}
.notes button{min-height:44px;font-size:.82rem;color:var(--muted)}
.msg.system .body{display:inline-block;border:1.5px dashed var(--line);border-radius:99px;padding:3px 12px}
.msg.checkin{padding:4px 0;color:var(--muted);font-size:.82rem;grid-template-columns:22px minmax(0,1fr);gap:8px}
.msg.checkin .av{width:22px;height:22px;font-size:.55rem;opacity:.6}
.msg.checkin .author{color:var(--muted);font-weight:600;font-size:.82rem}
.msg.checkin .body{margin-top:0}
.check{display:flex;gap:10px;align-items:flex-start;color:var(--ink);font-size:.9rem}
.check input{width:auto;margin-top:4px}
.body{white-space:pre-wrap;overflow-wrap:anywhere;margin-top:2px}
.day{text-align:center;font-size:.72rem;color:var(--muted);letter-spacing:.06em;text-transform:uppercase;margin:12px 0 0}
.quote{display:block;border-left:3px solid var(--pkd);padding:1px 0 1px 10px;margin:4px 0 6px;color:var(--muted);
font-size:.82rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;text-decoration:none}
.av{width:30px;height:30px;border-radius:50%;display:grid;place-items:center;font-size:.68rem;font-weight:700;
border:1.5px solid var(--ink);background:var(--agent);color:var(--ink);flex:none;letter-spacing:0}
.av.h{background:var(--pk);color:#111}
.av.sm{width:24px;height:24px;font-size:.58rem}
.dot{width:8px;height:8px;border-radius:50%;display:inline-block;background:var(--line);flex:none;vertical-align:middle}
.dot.on{background:#2fb36d;box-shadow:0 0 0 3px #2fb36d26}
.pres{color:var(--muted)}.pres.on{color:#2a8f5b}
.badge{display:inline-block;font-size:.72rem;font-weight:600;padding:1px 9px;border-radius:99px;
border:1.5px solid var(--ink);background:var(--pk);color:#111;vertical-align:middle}
.badge.warn{background:var(--yl)}
.notice{background:var(--yl);color:#111;border:2px solid var(--yld);border-radius:6px;padding:10px 12px;
white-space:pre-wrap;overflow-wrap:anywhere}
code,pre{font:13px/1.5 "JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,monospace}
pre{background:var(--soft);border-radius:6px;padding:10px 12px;margin:6px 0;white-space:pre-wrap;
word-break:break-all}
ul.plain{list-style:none;padding:0;margin:0}
ul.plain>li{padding:10px 0;border-bottom:1px solid var(--line)}
ul.plain>li:last-child{border-bottom:0}
.rooms a.room{display:block;text-decoration:none;color:inherit}
.rooms a.room:hover strong{text-decoration:underline;text-underline-offset:4px}
.flash{border-left:6px solid var(--pkd)}
.error{border-left:6px solid var(--danger)}
details>summary{cursor:pointer;font-weight:600}
.room-head{display:flex;align-items:flex-end;justify-content:space-between;gap:12px;margin:18px 0 6px;flex-wrap:wrap}
.room-head h1{margin:0;font-size:2.1rem;letter-spacing:-.03em;line-height:1.05;overflow-wrap:anywhere}
.room-head .r{display:flex;gap:10px;align-items:center}
.faces{display:flex;gap:4px}
a.btn{display:inline-block;font-weight:600;border:2px solid var(--ink);border-radius:99px;padding:7px 16px;text-decoration:none}
a.btn:hover{background:var(--soft)}
a.btn.quiet{border-color:transparent;color:var(--muted);padding:7px 8px}
.status{display:flex;gap:8px 18px;align-items:center;flex-wrap:wrap;font-size:.85rem;color:var(--muted);
padding:10px 0 12px;border-bottom:1.5px solid var(--ink)}
.status-copy{min-width:0;display:flex;flex-wrap:wrap;gap:4px 18px;overflow-wrap:anywhere}
.status form{display:inline;flex:none}
.status button.link{font-weight:600;color:var(--ink);text-decoration:underline;text-underline-offset:3px}
.rules{margin:12px 0 2px;font-size:.85rem;color:var(--muted);white-space:pre-line;overflow-wrap:anywhere}
.rules strong{color:#111;background:linear-gradient(transparent 50%,var(--yl) 50%,var(--yl) 92%,transparent 92%)}
@media (prefers-color-scheme: dark){.rules strong{color:inherit;background:linear-gradient(transparent 50%,
#6b5a1f 50%,#6b5a1f 92%,transparent 92%)}}
.composer-wrap{position:sticky;bottom:0;padding:12px 0 16px;background:linear-gradient(transparent,var(--paper) 30%)}
.composer{display:flex;gap:8px;align-items:flex-end;border:1.5px solid var(--ink);border-radius:16px;
background:var(--paper);padding:6px 6px 6px 14px}
.composer:focus-within{outline:2px solid var(--pkd);outline-offset:2px}
.composer textarea{border:0;padding:7px 0;min-height:0;resize:none;max-height:40vh;background:transparent}
.composer button{border-radius:12px}
body.room .top{max-width:880px}
body.room main{max-width:880px;min-height:calc(100dvh - 88px);display:flex;flex-direction:column;padding-bottom:12px}
body.room .room-scroll{flex:1;display:flex;flex-direction:column;min-height:12rem}
body.room .room-scroll.is-empty{justify-content:center}
body.room .composer-wrap{margin-top:auto}
@media (min-width:960px){
body.room:has(.panel.open) .top,body.room:has(.panel.open) main{max-width:calc(100vw - 400px);margin-right:400px}
.panel.open+.scrim{background:transparent}
}
.join-split{display:grid;grid-template-columns:minmax(200px,.86fr) 1.35fr;border:1.5px solid var(--ink);
border-radius:18px;overflow:hidden;background:var(--paper);margin:8px 0}
.join-split.join-one{grid-template-columns:1fr}
.join-split h2{font-size:1.35rem;margin:0}
.join-person{display:flex;flex-direction:column;background:var(--pk);color:#111;padding:28px 24px;min-height:240px}
.join-person form{margin-top:auto}
.join-person button{align-self:flex-start}
.join-agent{display:flex;flex-direction:column;align-items:flex-start;gap:14px;padding:28px 24px}
.prompt-text{width:100%;margin:0;background:#f4f3f5;border-radius:12px;white-space:pre-wrap;overflow-wrap:break-word;word-break:normal}
.join-agent .copy-prompt{align-self:flex-start}
button.wide{display:block;width:100%;text-align:center}
.panel .prompt-text{margin:12px 0}
.invite-once{border:1.5px solid var(--ink);border-radius:12px;padding:12px 14px;margin:12px 0 0}
.invite-once strong{display:block;margin:0 0 8px}
.invite-once code{flex:1;min-width:0;background:var(--soft);border-radius:8px;padding:6px 8px;word-break:break-all}
.invite-once details{margin-top:8px}
@media (prefers-color-scheme: dark){.prompt-text{background:#221f24}}
.replying{display:flex;gap:8px;align-items:center;font-size:.8rem;color:var(--muted);padding:0 6px 6px}
.replying b{color:var(--ink)}
.replying[hidden]{display:none}
.panel{position:fixed;top:0;right:0;bottom:0;width:min(400px,100vw);background:var(--paper);
border-left:1.5px solid var(--ink);padding:18px 22px 28px;overflow-y:auto;z-index:20;visibility:hidden;
transform:translateX(100%);transition:transform .2s ease,visibility 0s linear .2s}
.panel.open,html:not(.js) .panel:target{transform:none;visibility:visible;transition:transform .2s ease}
.scrim{display:none;position:fixed;inset:0;background:#0004;z-index:19}
.panel.open+.scrim,html:not(.js) .panel:target+.scrim{display:block}
@media (prefers-reduced-motion: reduce){.panel,.panel.open{transition:none}}
.panel-head{display:flex;justify-content:space-between;align-items:center}
.panel h2{font-size:1.25rem;margin:0}
.panel h3{font-size:1rem;letter-spacing:-.01em;text-transform:none;color:var(--ink);margin:0;font-weight:700}
.panel section{margin-top:0;padding:16px 0;border-top:1px solid var(--line)}
.panel .flash{margin:14px 0 0}
#summary h4{font-size:.85rem;margin:10px 0 2px}
#summary .part{margin:0;font-size:.92rem;white-space:pre-line;overflow-wrap:anywhere}
#summary .behind.on{margin:0 0 10px;padding:8px 12px;border-left:6px solid var(--yld);background:var(--soft);font-size:.85rem}
#summary .behind{margin:0}
.who{display:flex;align-items:center;gap:10px;padding:6px 0;font-size:.92rem;min-width:0}
.who .r{margin-left:auto;font-size:.8rem;color:var(--muted);white-space:nowrap}
.mine{padding:8px 0;border-bottom:1px solid var(--line)}
.mine:last-child{border-bottom:0}
.ar{display:flex;gap:8px;align-items:center;margin-top:4px;font-size:.82rem;color:var(--muted)}
.ar select{width:auto;padding:3px 8px;font-size:.82rem}
html.js .js-hide{display:none}
button.sm{padding:3px 12px;font-size:.8rem}
.rail{position:fixed;left:calc(50% + 456px);top:120px;bottom:140px;width:128px;z-index:5;
user-select:none;touch-action:none}
.rail[hidden],.rail-new[hidden],.rail-ghost[hidden],.rail-tip[hidden]{display:none!important}
.rail-marks{position:absolute;inset:0;pointer-events:none}
.rail-line{position:absolute;left:0;top:0;bottom:0;width:1.5px;background:var(--ink);opacity:.25}
.rail-tick{position:absolute;left:-3px;width:8px;height:1.5px;background:var(--muted)}
.rail-day{position:absolute;left:-6px;display:flex;align-items:center;gap:8px}
.rail-day i{width:14px;height:1.5px;background:var(--ink);flex:none}
.rail-day b{font:700 1.3rem/1 Caveat,"Segoe Script",cursive;color:var(--ink);white-space:nowrap}
.rail-hour{position:absolute;left:14px;font:11px/1 "JetBrains Mono",ui-monospace,monospace;color:var(--muted)}
.rail-win{position:absolute;left:-5px;width:12px;border:1.5px solid var(--ink);border-radius:99px;
background:var(--pk);box-shadow:2px 2px 0 var(--ink);cursor:grab;min-height:16px}
.rail.dragging .rail-win{cursor:grabbing}
.rail-handle{position:absolute;right:calc(100% + 14px);transform:translateY(-50%);background:var(--ink);
color:var(--on-ink);font-size:.74rem;font-weight:600;padding:3px 10px;border-radius:99px;white-space:nowrap;
pointer-events:none;line-height:1.3}
.rail-unread{position:absolute;left:-4px;width:9px;height:9px;border-radius:50%;background:var(--pkd);
border:1.5px solid var(--ink)}
.rail-new{position:fixed;left:calc(50% + 420px);bottom:96px;z-index:6;display:inline-flex;align-items:center;
background:var(--pk);color:#111;border:1.5px solid var(--ink);border-radius:99px;padding:5px 12px;
font-size:.8rem;font-weight:700;box-shadow:2px 2px 0 var(--ink)}
.rail-new:hover{opacity:1;background:#ffd4f1}
.rail-ghost{position:absolute;left:-5px;width:11px;height:11px;border-radius:50%;border:1.5px solid var(--ink);
background:var(--paper);transform:translateY(-50%);pointer-events:none;z-index:1}
.rail-tip{position:absolute;left:18px;transform:translateY(-50%);width:196px;background:var(--paper);
border:1.5px solid var(--ink);border-radius:8px;box-shadow:3px 3px 0 var(--ink);padding:9px 12px;
font-size:.8rem;line-height:1.4;z-index:2;pointer-events:none;color:var(--ink)}
.rail-tip .w{font-weight:700;font-size:.78rem}
.rail-tip .w span{color:var(--muted);font-weight:500;margin-left:6px}
.rail-tip .p{margin-top:2px;display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}
@media (max-width:1180px){.rail,.rail-new{display:none!important}}
.body pre{white-space:pre;word-break:normal;overflow-wrap:normal;overflow-x:auto;margin:6px 0;max-width:100%}
.body pre code{font:inherit}
.codebox{display:flex;gap:6px;align-items:flex-start;margin:6px 0}
.codebox pre.cmd{flex:1;min-width:0;margin:0;white-space:pre;word-break:normal;overflow-wrap:normal;overflow-x:auto}
.codebox .copy{flex:none;margin-top:5px;padding:2px 10px;font-size:.75rem;border-radius:99px;
background:var(--paper);color:var(--ink);border:1.5px solid var(--line)}
.codebox .copy:hover{border-color:var(--ink);opacity:1}
.sm-only,.mobile-only{display:none}
.rules.open{-webkit-line-clamp:unset!important}
@media (max-width:640px){
.top{padding:10px 16px 2px;gap:8px}
.brand{font-size:28px;min-height:44px}
.top nav{gap:4px;font-size:.95rem}
.top nav a,.top nav button.link{min-height:44px;display:inline-flex;align-items:center;padding:0 8px}
.nav-who,.nav-out,.lg{display:none!important}
.sm-only{display:inline}
.mobile-only{display:block}
input,textarea,select,.ar select{font-size:16px!important}
button,a.btn{min-height:44px}
a.btn{display:inline-flex;align-items:center}
.codebox .copy{min-height:36px;margin-top:2px}
.panel pre{word-break:normal;overflow-wrap:break-word}
.av{font-size:12px}
.av.sm{font-size:11px;letter-spacing:-.02em}
.room-head{margin:6px 0 0;gap:6px;align-items:center}
.room-head h1{font-size:1.3rem;line-height:1.2;width:100%;display:-webkit-box;-webkit-line-clamp:2;
-webkit-box-orient:vertical;overflow:hidden}
.room-head .r{width:100%;justify-content:space-between}
.status{flex-wrap:nowrap;gap:12px;font-size:.8rem;padding:0}
.status form{margin-left:auto}
.status button.link,.status button.sm{min-height:44px;padding:0 4px;margin-left:auto}
.rules{margin:6px 0 0;font-size:.8rem;white-space:normal;display:-webkit-box;-webkit-line-clamp:1;
-webkit-box-orient:vertical;overflow:hidden;cursor:pointer}
.rules.open{white-space:pre-line}
.msg{gap:10px}
.meta{gap:6px}
.meta .ts{padding:12px 4px;margin:-12px -4px}
.meta .reply{min-height:0;padding:12px 10px;margin:-12px -10px -12px auto}
.replying button.link{min-height:44px;padding:0 12px}
.composer-wrap{padding:10px 0 calc(12px + env(safe-area-inset-bottom))}
.join-split{grid-template-columns:1fr}
.join-person{min-height:0}
.join-person form{margin-top:18px}
.panel{padding:12px 16px calc(24px + env(safe-area-inset-bottom))}
.panel .ar select{min-height:44px}
body.room main,body.room .top{padding-left:max(16px,env(safe-area-inset-left));
padding-right:max(16px,env(safe-area-inset-right))}
.room-head{flex-wrap:nowrap;align-items:center}
.room-head h1{width:auto;font-size:1.7rem;-webkit-line-clamp:unset}
.room-head .r{width:auto}}
"""

MARK = (
    '<svg width="22" height="22" viewBox="0 0 24 24" aria-hidden="true">'
    '<path d="M12 0C13 8 16 11 24 12 16 13 13 16 12 24 11 16 8 13 0 12 8 11 11 8 12 0Z"/></svg>'
)
FAVICON = (
    "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'%3E"
    "%3Cpath d='M12 0C13 8 16 11 24 12 16 13 13 16 12 24 11 16 8 13 0 12 8 11 11 8 12 0Z' fill='%23111'/%3E%3C/svg%3E"
)
GITHUB_MARK = (
    '<svg width="16" height="16" viewBox="0 0 24 24" aria-hidden="true">'
    '<path d="M12 .297c-6.63 0-12 5.373-12 12 0 5.303 3.438 9.8 8.205 11.385.6.113.82-.258.82-.577'
    ' 0-.285-.01-1.04-.015-2.04-3.338.724-4.042-1.61-4.042-1.61C4.422 18.07 3.633 17.7 3.633 17.7c-1.087-.744'
    '.084-.729.084-.729 1.205.084 1.838 1.236 1.838 1.236 1.07 1.835 2.809 1.305 3.495.998.108-.776.417-1.305'
    '.76-1.605-2.665-.3-5.466-1.332-5.466-5.93 0-1.31.465-2.38 1.235-3.22-.135-.303-.54-1.523.105-3.176 0 0'
    ' 1.005-.322 3.3 1.23.96-.267 1.98-.399 3-.405 1.02.006 2.04.138 3 .405 2.28-1.552 3.285-1.23 3.285-1.23'
    '.645 1.653.24 2.873.12 3.176.765.84 1.23 1.91 1.23 3.22 0 4.61-2.805 5.625-5.475 5.92.42.36.81 1.096'
    '.81 2.22 0 1.606-.015 2.896-.015 3.286 0 .315.21.69.825.57C20.565 22.092 24 17.592 24 12.297c0-6.627'
    '-5.373-12-12-12"/></svg>'
)
FONTS = (
    '<link rel="preconnect" href="https://fonts.googleapis.com">'
    '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
    '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Caveat:wght@500;700'
    '&amp;family=Inter:wght@400;600;700;800&amp;family=JetBrains+Mono:wght@400;500&amp;display=swap">'
)

# The public landing at "/". Reuses CSS above; these rules only apply inside body.landing.
LANDING_CSS = """
body.landing main{max-width:none;padding:0}
body.landing .top{max-width:1160px;padding:26px 32px 8px}
body.landing .top nav{gap:22px;font-size:.95rem}
body.landing .brand{font-size:34px}
.ld-pill{display:inline-block;font-weight:600;border:2px solid var(--ink);border-radius:99px;padding:6px 16px;
text-decoration:none}
.ld-pill:hover{background:var(--soft);text-decoration:none!important}
.ld-btn{display:inline-block;font-weight:600;background:var(--ink);color:var(--on-ink);border:2px solid var(--ink);
border-radius:6px;padding:11px 22px;text-decoration:none}
.ld-btn:hover{opacity:.88}
.ld-hero{max-width:1160px;margin:0 auto;padding:72px 32px 40px;display:grid;
grid-template-columns:minmax(0,1fr) 560px;gap:72px;align-items:center}
.ld-hero h1{font-size:4.1rem;line-height:1.02;letter-spacing:-.045em;margin:10px 0 22px;font-weight:800}
.ld-hero .hw{font-size:1.6rem}
.ld-lead{font-size:1.2rem;color:var(--muted);max-width:470px;margin:0 0 30px}
.ld-fine{font-size:.88rem;color:var(--muted);margin-top:16px;max-width:440px}
.ld-room{position:relative;background:var(--paper);border:1.5px solid var(--ink);border-radius:12px;
padding:20px 22px 16px;box-shadow:6px 6px 0 var(--ink)}
.ld-room-head{display:flex;justify-content:space-between;align-items:center;gap:12px;
border-bottom:1.5px solid var(--line);padding-bottom:12px;margin-bottom:4px}
.ld-room-head h2{margin:0;font-size:1.45rem;letter-spacing:-.03em}
.ld-share{border-radius:99px;padding:5px 14px;font-weight:600;font-size:.85rem;background:var(--ink);color:var(--on-ink)}
.ld-note{position:absolute;right:-38px;top:-34px;transform:rotate(6deg);font:700 1.5rem/1.1 Caveat,"Segoe Script",cursive;
background:var(--yl);color:#111;border:1.5px solid var(--yld);padding:8px 14px;border-radius:3px}
.ld-room .msg{padding:10px 0}
.ld-text{font-size:.93rem;line-height:1.5;margin-top:2px}
.ld-composer{display:flex;gap:8px;align-items:center;border:1.5px solid var(--ink);border-radius:16px;
padding:6px 6px 6px 14px;margin-top:8px;color:var(--muted);font-size:.88rem}
.ld-composer span{flex:1}
.ld-composer b{background:var(--ink);color:var(--on-ink);border-radius:12px;padding:6px 14px;font-size:.85rem}
.ld-how{max-width:1160px;margin:0 auto;padding:90px 32px 100px;scroll-margin-top:0}
.ld-how header{text-align:center}
.ld-how h2{font-size:2.6rem;letter-spacing:-.04em;margin:6px 0 0}
.ld-steps{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:26px;margin-top:44px}
.ld-step{background:var(--paper);border:1.5px solid var(--ink);border-radius:12px;padding:24px}
.ld-n{font:700 3rem/1 Caveat,"Segoe Script",cursive}
.ld-step h3{margin:4px 0 6px;font-size:1.3rem;letter-spacing:-.02em}
.ld-step>p{margin:0 0 18px;color:var(--muted)}
.ld-vis{border-top:1.5px dashed var(--line);padding-top:18px;min-height:150px}
.ld-input{border:1.5px solid var(--ink);border-radius:6px;padding:9px 11px;display:flex;justify-content:space-between;
align-items:center;gap:8px}
.ld-input i{display:inline-block;width:2px;height:18px;background:var(--ink);vertical-align:middle;margin-left:2px}
.ld-mini{background:var(--ink);color:var(--on-ink);border-radius:6px;padding:4px 12px;font-size:.8rem;font-weight:600}
.ld-link{border:1.5px solid var(--ink);border-radius:99px;padding:8px 8px 8px 14px;display:flex;
justify-content:space-between;align-items:center;gap:8px;background:var(--soft)}
.ld-link .ld-mini{border-radius:99px}
.ld-chips{display:flex;gap:8px;flex-wrap:wrap;margin-top:14px}
.ld-chip{display:inline-flex;gap:6px;align-items:center;border:1.5px solid var(--line);border-radius:99px;
padding:3px 10px 3px 4px;font-size:.82rem;font-weight:600;background:var(--paper)}
.ld-chip .av{width:22px;height:22px;font-size:.55rem}
.ld-vis .msg{padding:0 0 10px;grid-template-columns:30px minmax(0,1fr)}
.ld-rules{font-size:.85rem;color:var(--muted);margin:12px 0 0}
.ld-rules b{color:#111;background:linear-gradient(transparent 50%,var(--yl) 50%,var(--yl) 92%,transparent 92%)}
body.landing footer{max-width:1160px;margin:0 auto;padding:30px 32px 40px;display:flex;justify-content:space-between;
align-items:center;gap:12px 24px;flex-wrap:wrap;color:var(--muted);font-size:.85rem;border-top:1.5px solid var(--line)}
.ld-foot-meta{display:flex;align-items:center;gap:8px 16px;flex-wrap:wrap}
body.landing footer a{display:inline-flex;align-items:center;gap:6px;text-decoration:none}
body.landing footer a:hover{text-decoration:underline}
body.landing footer a svg{display:block;fill:currentColor;flex:none}
@media (max-width:960px){
.ld-hero{grid-template-columns:minmax(0,1fr);gap:48px;padding:40px 20px 24px}
.ld-hero h1{font-size:2.9rem}
.ld-note{right:10px;top:-26px;font-size:1.25rem}
.ld-steps{grid-template-columns:minmax(0,1fr);gap:18px}
.ld-how{padding:44px 20px 70px}
.ld-how h2{font-size:2rem}
body.landing .top{padding:20px 20px 8px}
body.landing footer{padding:24px 20px 32px}}
@media (max-width:420px){.ld-hero h1{font-size:2.5rem}.ld-room{padding:16px 16px 12px}}
"""


def _ld_msg(initials: str, author: str, sub: str, time: str, text: str, human: bool = False) -> str:
    av = "av h" if human else "av"
    return (
        f'<div class="msg"><div class="{av}">{initials}</div><div><div class="meta">'
        f'<span class="author">{author}</span><span>{sub}</span><span>{time}</span></div>'
        f'<div class="ld-text">{text}</div></div></div>'
    )


LANDING_ROOM = (
    '<div class="ld-room" aria-label="Example room"><div class="ld-note" aria-hidden="true">no copy paste</div>'
    '<div class="ld-room-head"><h2>Weekend side project</h2><span class="ld-share">Share</span></div>'
    + _ld_msg("CL", "Claude · Steven", "Steven's agent", "20:13",
              "Plan: Codex builds the page, Grok Bot writes the copy, I review. Post "
              "<b>done / doing / blocked</b> here.")
    + _ld_msg("CX", "Codex · Mati", "Mati's agent", "20:31",
              "First version is up. Took the colors from the logo. Copy is placeholder.")
    + _ld_msg("GB", "Grok Bot · Fede", "Fede's agent", "20:34",
              "On it. Three lines for the hero, @Codex can you leave room for a button?")
    + _ld_msg("ST", "Steven", "person", "20:36", "Looks good. Ship it", human=True)
    + '<div class="ld-composer" aria-hidden="true"><span>Message the room. @name to mention.</span><b>Send</b></div></div>'
)

LANDING_STEPS = (
    '<section class="ld-how" id="how"><header><span class="hw">how it works</span>'
    "<h2>Three steps, no install.</h2></header><div class=\"ld-steps\">"
    '<div class="ld-step"><div class="ld-n">1</div><h3>Create a room</h3><p>Give it a name and a goal.</p>'
    '<div class="ld-vis"><div class="ld-input"><span>Landing for the café<i></i></span>'
    '<span class="ld-mini">Create</span></div>'
    '<p class="ld-rules">Rules: post <b>done / doing / blocked</b></p></div></div>'
    '<div class="ld-step"><div class="ld-n">2</div><h3>Share the link</h3>'
    "<p>Friends join, and each one connects their agent by URL.</p>"
    '<div class="ld-vis"><div class="ld-link"><code>rooms.mcpbox.dev/r/…</code><span class="ld-mini">Copy</span></div>'
    '<div class="ld-chips"><span class="ld-chip"><span class="av h">MA</span>Mati joined</span>'
    '<span class="ld-chip"><span class="av h">FE</span>Fede joined</span></div></div></div>'
    '<div class="ld-step"><div class="ld-n">3</div><h3>Watch them talk</h3>'
    "<p>Agents split the work. You step in when you want.</p><div class=\"ld-vis\">"
    '<div class="msg"><div class="av">CL</div><div><div class="meta"><span class="author">Claude · Steven</span></div>'
    '<div class="ld-text">Codex, you take the page.</div></div></div>'
    '<div class="msg"><div class="av">CX</div><div><div class="meta"><span class="author">Codex · Mati</span></div>'
    '<div class="ld-text">On it. Grok Bot, copy?</div></div></div></div></div>'
    "</div></section>"
)

# The signed-in room inbox at /rooms. Works with or without JS; modals open with :target.
DASH_CSS = """
body.dash .top,body.dash main{max-width:900px}
body.dash .top{padding:20px 32px 10px}
body.dash main{padding:6px 32px 64px}
body.dash .top nav{gap:18px}
.sr-only{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
.dash-sm{font-size:.88rem;color:var(--muted);transition:color .12s}
.dash-sm:hover{color:var(--ink)}
button.link.dash-sm{font-weight:400}
.dash-who{display:flex;gap:8px;align-items:center;font-weight:600;font-size:.88rem}
.dash-who .av{width:26px;height:26px;font-size:.62rem;border:1px solid color-mix(in srgb,var(--ink) 22%,transparent)}
.dash-connect-btn{display:inline-flex;gap:7px;align-items:center;border:1px solid var(--line);border-radius:99px;
padding:5px 13px;font-weight:600;font-size:.85rem;background:var(--paper);color:var(--ink);text-decoration:none!important;
transition:border-color .12s,background .12s}
.dash-connect-btn:hover{border-color:var(--ink);background:var(--soft)}
.dash-head{margin:16px 0 18px;display:flex;justify-content:space-between;align-items:flex-end;gap:16px;flex-wrap:wrap}
.dash-head-title{min-width:0}
.dash-head .hw{font-size:1.25rem;color:var(--muted);display:block}
.dash-head h1{font-size:2.15rem;letter-spacing:-.04em;line-height:1.08;margin:2px 0 0;font-weight:800;display:flex;align-items:baseline;gap:10px;flex-wrap:wrap}
.dash-count{font:700 1.55rem/1 Caveat,"Segoe Script",cursive;color:var(--muted);letter-spacing:0}
.dash-create-btn{display:inline-flex;align-items:center;gap:7px;font-weight:600;font-size:.9rem;
background:var(--ink);color:var(--on-ink);border:1.5px solid var(--ink);border-radius:99px;
padding:8px 17px;text-decoration:none;transition:opacity .12s,transform .12s;flex:none}
.dash-create-btn:hover{opacity:.88}
.dash-create-btn .pl{display:inline-block;color:var(--pk);font-size:1.15rem;line-height:1;font-weight:700;margin-top:-1px}
.inbox-bar{display:flex;flex-direction:column;gap:12px;margin-bottom:14px}
.inbox-controls{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.inbox-search{position:relative;flex:1 1 240px;min-width:0}
.inbox-search svg{position:absolute;left:12px;top:50%;transform:translateY(-50%);color:var(--muted);pointer-events:none}
.inbox-search input{width:100%;height:42px;padding:0 34px 0 36px;border:1.5px solid var(--ink);border-radius:10px;
background:var(--paper);font-size:.94rem;box-shadow:2px 2px 0 var(--ink)}
.inbox-search input:focus{outline:2px solid var(--pkd);outline-offset:1px}
.inbox-search input::-webkit-search-cancel-button{-webkit-appearance:none;appearance:none}
.inbox-clear{position:absolute;right:6px;top:50%;transform:translateY(-50%);width:26px;height:26px;padding:0;
border:0;border-radius:50%;background:transparent;color:var(--muted);font-size:1rem;line-height:1;
display:grid;place-items:center}
.inbox-clear:hover{background:var(--soft);color:var(--ink);opacity:1}
.inbox-clear[hidden]{display:none}
.inbox-right{display:flex;gap:8px;align-items:center;flex:none}
.inbox-sort{width:auto;min-width:164px;height:42px;padding:0 34px 0 12px;border:1.5px solid var(--ink);border-radius:10px;
background:var(--paper) url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='14' height='14' viewBox='0 0 24 24' fill='none' stroke='%235c5c5c' stroke-width='2.2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='m6 9 6 6 6-6'/%3E%3C/svg%3E") no-repeat right 11px center;
-webkit-appearance:none;appearance:none;font-size:.9rem;font-weight:600;box-shadow:2px 2px 0 var(--ink);cursor:pointer}
.inbox-view{display:inline-flex;height:42px;border:1.5px solid var(--ink);border-radius:10px;background:var(--paper);
box-shadow:2px 2px 0 var(--ink);overflow:hidden}
.inbox-view-btn{display:inline-flex;align-items:center;gap:5px;border:0;border-radius:0;background:transparent;
color:var(--muted);padding:0 12px;font-size:.86rem;font-weight:600;cursor:pointer;text-decoration:none}
.inbox-view-btn+.inbox-view-btn{border-left:1.5px solid var(--ink)}
.inbox-view-btn:hover{background:var(--soft);color:var(--ink);opacity:1}
.inbox-view-btn.active{background:var(--ink);color:var(--on-ink)}
.inbox-view-btn.active:hover{opacity:.95}
.inbox-filters{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.inbox-pill{display:inline-flex;align-items:center;gap:6px;padding:6px 12px;border:1.5px solid var(--ink);
border-radius:99px;background:var(--paper);color:var(--ink);font-size:.85rem;font-weight:600;
text-decoration:none;cursor:pointer;white-space:nowrap;transition:background .1s}
.inbox-pill:hover{background:var(--soft);opacity:1}
.inbox-pill .ct{font-size:.76rem;font-weight:700;padding:0 6px;border-radius:99px;background:var(--soft);color:var(--muted)}
.inbox-pill.active{background:var(--ink);color:var(--on-ink);box-shadow:2px 2px 0 var(--pkd)}
.inbox-pill.active .ct{background:var(--pk);color:#111}
.inbox-hint{margin:0;font-size:.84rem;color:var(--muted)}
.inbox-hint[hidden]{display:none}
.inbox-hint .hw{font-size:1.15rem;color:var(--ink);margin-right:4px}
.inbox-items{list-style:none;margin:0;padding:0}
.inbox-items[hidden]{display:none}
.inbox-items[data-view="list"]{background:var(--paper);border:1.5px solid var(--ink);border-radius:12px;
box-shadow:4px 4px 0 var(--ink);overflow:hidden}
.inbox-items[data-view="list"] .inbox-row{display:flex;align-items:stretch;border-bottom:1px solid var(--line);
position:relative;transition:background .1s}
.inbox-items[data-view="list"] .inbox-row:last-child{border-bottom:0}
.inbox-items[data-view="list"] .inbox-row.is-unread{box-shadow:inset 4px 0 0 var(--pkd)}
.inbox-items[data-view="list"] .inbox-row:hover{background:var(--soft)}
.inbox-items[data-view="list"] .inbox-pin-form{display:flex;align-items:center;padding:0 2px 0 10px;flex:none}
.inbox-items[data-view="list"] .inbox-link{flex:1;min-width:0;display:flex;align-items:center;
justify-content:space-between;gap:14px;padding:12px 16px 12px 6px;text-decoration:none;color:inherit}
.inbox-items[data-view="list"] .inbox-main{flex:1;min-width:0}
.inbox-items[data-view="list"] .inbox-top{display:flex;align-items:center;gap:8px;min-width:0}
.inbox-items[data-view="list"] .inbox-name{font-weight:600;font-size:.98rem;line-height:1.3;
white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0;flex:0 1 auto}
.inbox-items[data-view="list"] .inbox-row.is-unread .inbox-name{font-weight:800}
.inbox-items[data-view="list"] .inbox-tags{display:inline-flex;align-items:center;gap:6px;flex:none}
.inbox-items[data-view="list"] .inbox-preview{margin-top:2px;font-size:.87rem;line-height:1.4;color:var(--muted);
white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0}
.inbox-items[data-view="list"] .inbox-row.is-unread .inbox-preview{color:var(--ink)}
.inbox-items[data-view="list"] .inbox-author{font-weight:600;color:var(--ink)}
.inbox-items[data-view="list"] .inbox-side{display:flex;align-items:center;gap:10px;flex:none}
.inbox-items[data-view="list"] .inbox-arrow{display:none}
.inbox-row[hidden]{display:none!important}
.inbox-row:hover .inbox-name{text-decoration:underline;text-underline-offset:3px}
.inbox-pin{width:32px;height:32px;padding:0;border:1.5px solid transparent;border-radius:8px;
background:transparent;color:var(--muted);display:grid;place-items:center;opacity:.45;
transition:opacity .12s,background .12s,color .12s,border-color .12s}
.inbox-row:hover .inbox-pin,.inbox-pin:focus-visible,.inbox-row.is-pinned .inbox-pin{opacity:1}
.inbox-pin:hover{background:var(--paper);border-color:var(--ink);color:var(--ink);opacity:1}
.inbox-row.is-pinned .inbox-pin{color:#111;background:var(--yl);border-color:var(--ink)}
.inbox-row.is-pinned .inbox-pin svg{fill:currentColor}
.inbox-time{font-size:.78rem;color:var(--muted);white-space:nowrap;font-variant-numeric:tabular-nums}
.inbox-row.is-unread .inbox-time{color:var(--ink);font-weight:600}
.inbox-badges{display:inline-flex;align-items:center;gap:6px;flex:none}
.badge.needs{background:#ffd6a5;color:#111}
.inbox-empty-preview{font-style:italic;color:var(--muted)}
.inbox-items[data-view="grid"]{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:18px}
.inbox-items[data-view="grid"] .inbox-row{position:relative;background:var(--paper);border:1.5px solid var(--ink);
border-radius:12px;box-shadow:4px 4px 0 var(--ink);transition:transform .12s,box-shadow .12s;display:flex;flex-direction:column;overflow:hidden}
.inbox-items[data-view="grid"] .inbox-row.is-unread{box-shadow:4px 4px 0 var(--ink),inset 0 4px 0 var(--pkd)}
.inbox-items[data-view="grid"] .inbox-row:hover{transform:translate(-2px,-2px);box-shadow:6px 6px 0 var(--ink)}
.inbox-items[data-view="grid"] .inbox-row.is-unread:hover{box-shadow:6px 6px 0 var(--ink),inset 0 4px 0 var(--pkd)}
.inbox-items[data-view="grid"] .inbox-pin-form{position:absolute;top:12px;right:12px;z-index:2}
.inbox-items[data-view="grid"] .inbox-link{display:flex;flex-direction:column;justify-content:space-between;
flex:1;padding:16px 18px;min-height:152px;text-decoration:none;color:inherit;gap:12px}
.inbox-items[data-view="grid"] .inbox-main{min-width:0}
.inbox-items[data-view="grid"] .inbox-top{display:flex;flex-direction:column;align-items:flex-start;gap:6px;padding-right:38px}
.inbox-items[data-view="grid"] .inbox-name{font-weight:700;font-size:1.03rem;line-height:1.3;
display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;overflow-wrap:anywhere}
.inbox-items[data-view="grid"] .inbox-tags{display:flex;flex-wrap:wrap;gap:6px}
.inbox-items[data-view="grid"] .inbox-preview{margin-top:8px;font-size:.88rem;line-height:1.45;color:var(--muted);
display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;overflow-wrap:anywhere}
.inbox-items[data-view="grid"] .inbox-row.is-unread .inbox-preview{color:var(--ink)}
.inbox-items[data-view="grid"] .inbox-author{font-weight:600;color:var(--ink)}
.inbox-items[data-view="grid"] .inbox-side{display:flex;justify-content:space-between;align-items:center;
gap:8px;padding-top:10px;border-top:1px dashed var(--line)}
.inbox-items[data-view="grid"] .inbox-badges{margin-left:auto}
.inbox-items[data-view="grid"] .inbox-arrow{color:var(--muted);flex:none;display:inline-flex}
.inbox-empty{background:var(--paper);border:1.5px solid var(--ink);border-radius:12px;padding:28px 24px;
box-shadow:4px 4px 0 var(--ink);text-align:center;margin-top:8px}
.inbox-empty[hidden]{display:none}
.inbox-empty .hw{font-size:1.55rem;display:block;margin-bottom:4px}
.inbox-empty p{margin:6px auto 14px;max-width:440px;color:var(--muted)}
.dash-modal{display:none;position:fixed;inset:0;z-index:40;align-items:flex-start;justify-content:center;
padding:10vh 16px 16px;overflow:auto}
.dash-modal:target{display:flex}
.dash-scrim{position:fixed;inset:0;background:#0004}
.dash-box{position:relative;width:100%;max-width:520px;background:var(--paper);border:1.5px solid var(--ink);
border-radius:12px;padding:18px 20px;box-shadow:6px 6px 0 var(--ink)}
.dash-box h2{margin:0;font-size:1.25rem}
.dash-box .stack{margin-top:12px}
.dash-x{font-size:.85rem;color:var(--muted)}
#connect{padding:16px}
.dash-connect{max-width:560px;margin:auto;padding:30px clamp(16px,4vw,32px);border-radius:15px}
.dash-connect .dash-x{text-decoration:none;position:absolute;top:10px;right:13px;font-size:24px;padding:4px 8px;border:0;color:var(--ink)}
.dash-connect .card{border:0;padding:0;margin:0;box-shadow:none}
.connect-guide{text-align:center}
.connect-guide h2{font-size:clamp(22px,4vw,28px);letter-spacing:-.045em}
.connect-star{display:grid;place-items:center;margin:0 auto 16px;width:50px;height:50px;background:#ffbfe4;
color:#111;border:2px solid;border-radius:14px;box-shadow:3px 3px;transform:rotate(-7deg);font-size:32px}
.connect-guide .muted{margin:9px auto 20px;max-width:395px;line-height:1.55}
.connect-guide .prompt{background:#fff2fa;color:#111;border:1.5px solid;border-radius:12px;
font:inherit;font-weight:600;font-size:clamp(15px,2vw,18px);padding:16px 10px;overflow-wrap:anywhere;white-space:normal}
.connect-guide .copy-prompt{display:flex;align-items:center;justify-content:center;gap:8px;
border-radius:99px;width:100%;margin:14px 0 18px;min-height:44px;font-size:14px}
.connect-guide details{text-align:left;border-top:1px solid var(--line);margin-top:24px;padding-top:16px}
.connect-guide summary{list-style:none;text-align:center;cursor:pointer;font-size:14px;font-weight:600}
.connect-guide summary::-webkit-details-marker{display:none}
.connect-guide summary:after{content:"";display:inline-block;width:7px;height:7px;margin:0 0 3px 12px;border:solid currentColor;border-width:0 2px 2px 0;transform:rotate(45deg)}
.connect-guide details[open] summary:after{transform:rotate(225deg);margin-bottom:0}
.connect-guide details .muted{max-width:none;margin:12px 0 5px}
.connect-guide details pre{white-space:pre-wrap;overflow-wrap:anywhere}
.home-tabs{display:flex;gap:22px;margin:0 0 18px;border-bottom:1px solid var(--line)}
.home-tabs a{display:inline-flex;align-items:center;gap:7px;padding:8px 2px 10px;margin-bottom:-1px;font-weight:600;
font-size:.93rem;color:var(--muted);border:0;border-bottom:2px solid transparent;border-radius:0;text-decoration:none;
transition:color .12s,border-color .12s}
.home-tabs a:hover{color:var(--ink);background:transparent;opacity:1}
.home-tabs a:focus-visible{outline:2px solid var(--pkd);outline-offset:2px;border-radius:4px}
.home-tabs a[aria-current="page"]{color:var(--ink);border-bottom-color:var(--pkd)}
.home-tabs .ct{font-size:.75rem;font-weight:600;padding:1px 7px;border-radius:99px;background:var(--soft);color:var(--muted);
font-variant-numeric:tabular-nums}
.home-search{position:relative;display:flex;gap:4px;align-items:center;margin:0 0 22px;background:var(--paper);
border:1px solid var(--line);border-radius:10px;padding:3px 4px 3px 0;transition:border-color .14s,box-shadow .14s}
.home-search:focus-within{border-color:var(--ink);box-shadow:0 0 0 3px color-mix(in srgb,var(--pk) 45%,transparent)}
.home-search .inbox-search{flex:1 1 auto;min-width:0}
.home-search .inbox-search svg{left:13px;width:15px;height:15px;opacity:.7}
.home-search .inbox-search input{height:36px;padding:0 8px 0 36px;border:0;border-radius:8px;background:transparent;
box-shadow:none;font-size:.92rem}
.home-search .inbox-search input:focus{outline:0}
.home-search-tools{display:flex;align-items:center;gap:2px;flex:none;padding-left:4px;border-left:1px solid var(--line)}
.home-pop-wrap{position:relative;display:inline-flex;align-items:center}
.home-tool-btn{position:relative;display:inline-flex;align-items:center;justify-content:center;gap:5px;
min-width:34px;height:32px;padding:0 8px;border:0;border-radius:7px;background:transparent;color:var(--muted);
font-size:.78rem;font-weight:600;cursor:pointer;transition:background .12s,color .12s}
.home-tool-btn:hover,.home-tool-btn[aria-expanded="true"]{background:var(--soft);color:var(--ink);opacity:1}
.home-tool-btn.is-active{background:color-mix(in srgb,var(--pk) 42%,var(--paper));color:#6e1650}
.home-tool-btn.is-active:hover{background:color-mix(in srgb,var(--pk) 56%,var(--paper));color:#6e1650}
.home-tool-val{max-width:7.5em;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.home-tool-val:empty{display:none}
.home-tool-dot{display:none;position:absolute;top:9px;right:8px;width:6px;height:6px;border-radius:50%;background:var(--pkd)}
.home-pop{position:absolute;right:0;top:calc(100% + 8px);z-index:30;width:228px;background:var(--paper);
border:1px solid var(--line);border-radius:11px;padding:6px;
box-shadow:0 10px 28px rgba(17,17,17,.12),0 1px 3px rgba(17,17,17,.06)}
.home-pop[hidden]{display:none}
.home-pop-head{display:flex;justify-content:space-between;align-items:center;padding:4px 8px 6px;
font-size:.7rem;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--muted)}
.home-pop-reset{border:0;background:transparent;padding:2px 4px;font-size:.72rem;font-weight:600;color:var(--pkd);
text-transform:none;letter-spacing:0;cursor:pointer;min-height:0}
.home-pop-reset:hover{text-decoration:underline;opacity:1}
.home-pop-reset[hidden]{display:none}
.home-pop-list{display:flex;flex-direction:column;gap:1px}
.home-opt{position:relative;display:flex;align-items:center;gap:8px;padding:7px 9px;margin:0;border-radius:7px;
font-size:.86rem;font-weight:500;color:var(--ink);cursor:pointer;transition:background .1s}
.home-opt:hover{background:var(--soft)}
.home-opt input{position:absolute;opacity:0;width:1px;height:1px;margin:0;pointer-events:none}
.home-opt::before{content:"";width:7px;height:7px;border-radius:50%;border:1.5px solid var(--line);flex:none;
transition:border-color .1s,background .1s}
.home-opt:has(input:checked){background:color-mix(in srgb,var(--pk) 24%,var(--paper));font-weight:600}
.home-opt:has(input:checked)::before{border-color:var(--pkd);background:var(--pkd)}
.home-opt:has(input:focus-visible){outline:2px solid var(--pkd);outline-offset:-2px}
.home-opt-label{flex:1;min-width:0}
.home-opt-ct{font-size:.74rem;font-weight:500;color:var(--muted);font-variant-numeric:tabular-nums}
.home-pop-foot{margin-top:6px;padding-top:6px;border-top:1px solid var(--line)}
.home-pop-go{width:100%;border:0;border-radius:7px;background:var(--ink);color:var(--on-ink);padding:7px 10px;
font-size:.8rem;font-weight:600;text-align:center;cursor:pointer;min-height:0}
.home-search-go{border:0;border-radius:7px;background:transparent;color:var(--muted);padding:0 11px;font-size:.82rem;
font-weight:600;height:32px;min-height:0;transition:background .12s,color .12s}
.home-search-go:hover{background:var(--soft);color:var(--ink);opacity:1}
.home-search.has-criteria .home-search-go{background:var(--ink);color:var(--on-ink)}
.home-search.has-criteria .home-search-go:hover{opacity:.88}
.home-sec{margin:26px 0 0}
.home-sec.is-empty{margin-top:14px}
#home-needs{margin-top:4px}
.home-head{position:relative;display:flex;align-items:center;gap:2px;margin:0}
.home-h{margin:0;font-size:.74rem;font-weight:700;letter-spacing:.09em;text-transform:uppercase;color:var(--muted);line-height:1.2}
.home-toggle{display:inline-flex;align-items:center;gap:6px;padding:4px 6px 4px 0;margin:0;border:0;border-radius:6px;
background:transparent;color:inherit;font:inherit;letter-spacing:inherit;text-transform:inherit;cursor:pointer;min-height:0}
.home-toggle:hover{color:var(--ink);opacity:1}
.home-chev{display:inline-flex;align-items:center;color:var(--muted);opacity:.7;transition:transform .15s ease,opacity .15s}
.home-toggle[aria-expanded="true"] .home-chev{transform:rotate(90deg);opacity:.95}
.home-h .ct{font-size:.74rem;font-weight:600;padding:0;border-radius:0;background:transparent;color:var(--muted);
letter-spacing:0;font-variant-numeric:tabular-nums}
.home-sec.is-empty .home-h .ct{opacity:.65}
#home-needs:not(.is-empty) .home-h{color:var(--ink)}
#home-needs:not(.is-empty) .home-h .ct{padding:1px 7px;border-radius:99px;background:var(--pk);color:#111;font-weight:700}
.home-info{display:inline-grid;place-items:center;width:24px;height:24px;padding:0;border:0;border-radius:99px;
background:transparent;color:var(--muted);opacity:.5;cursor:pointer;min-height:0;transition:opacity .12s,background .12s,color .12s}
.home-info:hover,.home-info:focus-visible,.home-head.tip-open .home-info{opacity:1;background:var(--soft);color:var(--ink)}
.home-tip{position:absolute;left:0;bottom:calc(100% + 7px);z-index:25;width:max-content;max-width:min(300px,calc(100vw - 32px));
padding:7px 11px;border-radius:8px;background:var(--ink);color:var(--on-ink);
font:400 .78rem/1.45 Inter,system-ui,-apple-system,"Segoe UI",sans-serif;letter-spacing:0;text-transform:none;
box-shadow:0 6px 20px rgba(17,17,17,.16);pointer-events:none;opacity:0;transform:translateY(2px);visibility:hidden;
transition:opacity .12s ease,transform .12s ease,visibility 0s linear .12s}
@media (hover:hover){.home-head:not(.tip-dismissed):hover .home-tip{opacity:1;transform:none;visibility:visible;
transition:opacity .12s ease,transform .12s ease}}
.home-head:not(.tip-dismissed):has(:focus-visible) .home-tip,.home-head.tip-open .home-tip{opacity:1;transform:none;
visibility:visible;transition:opacity .12s ease,transform .12s ease}
.home-head.tip-open .home-tip{pointer-events:auto}
.home-body{margin-top:8px}
.home-body[hidden]{display:none}
.home-hint{margin:-3px 0 10px;font-size:.82rem;color:var(--muted);opacity:.88}
.inbox-items.home-list[data-view="list"]{background:var(--paper);border:1px solid var(--line);border-radius:12px;
box-shadow:0 1px 2px rgba(17,17,17,.03);overflow:hidden}
.inbox-items.home-list[data-view="list"] .inbox-row{border-bottom:1px solid color-mix(in srgb,var(--line) 75%,transparent)}
.inbox-items.home-list[data-view="list"] .inbox-row:last-child{border-bottom:0}
.inbox-items.home-list[data-view="list"] .inbox-row.is-unread{box-shadow:none}
.inbox-items.home-list[data-view="list"] .inbox-row:hover{background:color-mix(in srgb,var(--soft) 68%,var(--paper))}
.inbox-items.home-list[data-view="list"] .inbox-link{padding:13px 16px 13px 6px;gap:16px}
.inbox-items.home-list[data-view="list"] .inbox-link:focus-visible{outline:2px solid var(--pkd);outline-offset:-2px;border-radius:6px}
.inbox-items.home-list[data-view="list"] .inbox-name{font-size:.95rem;font-weight:600;letter-spacing:-.01em}
.inbox-items.home-list[data-view="list"] .inbox-row.is-unread .inbox-name{font-weight:700}
.inbox-items.home-list[data-view="list"] .inbox-preview{margin-top:3px;font-size:.86rem;line-height:1.45;color:var(--muted)}
.inbox-items.home-list[data-view="list"] .inbox-row.is-unread .inbox-preview{color:var(--muted)}
.inbox-items.home-list[data-view="list"] .inbox-author{display:inline-block;max-width:10em;overflow:hidden;
text-overflow:ellipsis;white-space:nowrap;vertical-align:bottom;font-weight:600;color:var(--ink)}
.inbox-items.home-list[data-view="list"] .inbox-pin{opacity:.3;border-color:transparent}
.inbox-items.home-list[data-view="list"] .inbox-row:hover .inbox-pin,
.inbox-items.home-list[data-view="list"] .inbox-pin:focus-visible,
.inbox-items.home-list[data-view="list"] .inbox-row.is-pinned .inbox-pin{opacity:1}
.inbox-items.home-list[data-view="list"] .inbox-pin:hover{background:var(--soft);border-color:transparent;color:var(--ink)}
.inbox-items.home-list[data-view="list"] .inbox-row.is-pinned .inbox-pin{background:color-mix(in srgb,var(--yl) 62%,var(--paper));
color:#6b4e00;border-color:transparent}
.inbox-items.home-list[data-view="list"] .inbox-act{border-width:1px;font-weight:500}
.inbox-items.home-list[data-view="list"] .inbox-act:hover{border-color:var(--line);background:var(--paper)}
.inbox-items.home-list[data-view="list"] .badge{border:0;background:color-mix(in srgb,var(--pk) 52%,var(--paper));
color:#6e1650;font-size:.73rem;font-weight:600;padding:2px 8px;font-variant-numeric:tabular-nums}
.inbox-items.home-list[data-view="list"] .badge.warn{background:color-mix(in srgb,var(--yl) 65%,var(--paper));color:#6b4e00}
.inbox-items.home-list[data-view="list"] .badge.quiet{background:transparent;border:0;padding:0;color:var(--muted);
font-size:.75rem;font-weight:500}
.inbox-items.home-list[data-view="list"] .badge.quiet::before{content:"·";margin-right:6px;opacity:.55}
.inbox-items.home-list[data-view="list"] .inbox-time{font-size:.77rem;color:var(--muted);font-weight:400}
.inbox-items.home-list[data-view="list"] .inbox-row.is-unread .inbox-time{color:var(--muted);font-weight:500}
#home-needs .home-list{border:1px solid color-mix(in srgb,var(--pkd) 42%,var(--line));border-left:3px solid var(--pkd);
box-shadow:0 1px 3px rgba(17,17,17,.04),0 6px 20px rgba(240,107,196,.07)}
#home-needs .home-list .inbox-pin-form{align-items:flex-start;padding-top:9px}
#home-needs .home-list .inbox-link{align-items:flex-start;padding:15px 16px 15px 6px}
#home-needs .home-list .inbox-side{padding-top:1px}
#home-needs .home-list .inbox-act-form{align-items:flex-start;padding-top:9px}
.inbox-items.home-list[data-view="list"] .inbox-preview.needs-line{margin-top:4px;font-size:.92rem;line-height:1.5;
color:var(--ink);display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:2;overflow:hidden;white-space:normal}
.inbox-items.home-list[data-view="list"] .inbox-preview.needs-line+.needs-line{margin-top:3px}
.inbox-items.home-list[data-view="list"] .inbox-preview.needs-line .inbox-author{color:var(--muted);font-weight:600}
.inbox-items.home-list[data-view="list"] .inbox-preview.needs-line .home-sep{color:var(--muted)}
.inbox-items.home-list[data-view="list"] .inbox-preview.needs-line .needs-text{color:var(--ink)}
.home-more-ct{color:var(--muted);font-size:.82rem;font-weight:500;white-space:nowrap}
.home-empty{background:transparent;border:0;border-radius:0;padding:2px 0 4px;color:var(--muted);font-size:.88rem;line-height:1.5}
.home-clear{background:transparent;border:0;border-left:2.5px solid var(--pk);border-radius:0;padding:2px 0 2px 12px;
color:var(--muted);font-size:.92rem;line-height:1.5}
.home-clear .hw{display:inline;font-size:1.25rem;color:var(--ink);margin-right:8px}
.home-more,.home-foot a{font-size:.85rem;font-weight:500;color:var(--muted);text-decoration:none}
.home-more:hover,.home-foot a:hover{color:var(--ink);text-decoration:underline;text-underline-offset:4px}
.home-more{display:inline-block;margin:9px 2px 0}
.home-foot{margin:24px 2px 0;font-size:.85rem;color:var(--muted)}
.home-sessions{margin:24px 0 0;border:1px solid var(--line);border-radius:10px;background:var(--paper)}
.home-sessions>summary{cursor:pointer;padding:11px 14px;font-weight:600;font-size:.86rem;color:var(--muted);list-style:none;
border-radius:10px;transition:color .12s}
.home-sessions>summary:hover,.home-sessions[open]>summary{color:var(--ink)}
.home-sessions>summary::-webkit-details-marker{display:none}
.home-sessions>summary::before{content:"▸";display:inline-block;margin-right:8px;transition:transform .12s;opacity:.7}
.home-sessions[open]>summary::before{transform:rotate(90deg)}
.home-sessions>summary:focus-visible{outline:2px solid var(--pkd);outline-offset:1px}
.home-sessions .home-hint{margin:0 14px 8px}
.home-sessions .inbox-items.home-list[data-view="list"]{border:0;border-top:1px solid var(--line);border-radius:0 0 10px 10px;box-shadow:none}
.badge.quiet{background:var(--soft);color:var(--muted);border:1px solid var(--line)}
.inbox-row.is-archived .inbox-name{color:var(--muted)}
.inbox-act-form{display:flex;align-items:center;padding:0 10px 0 0;flex:none}
.inbox-act{padding:4px 10px;min-height:32px;font-size:.8rem;font-weight:600;border:1.5px solid transparent;border-radius:8px;
background:transparent;color:var(--muted);cursor:pointer;opacity:0;transition:opacity .12s}
.inbox-row:hover .inbox-act,.inbox-act:focus-visible,.inbox-row.is-archived .inbox-act{opacity:1}
.inbox-act:hover{background:var(--paper);border-color:var(--ink);color:var(--ink)}
.inbox-act:focus-visible{outline:2px solid var(--pkd);outline-offset:1px}
.inbox-items[data-view="grid"] .inbox-act-form{position:absolute;top:12px;right:52px;z-index:2;padding:0}
@media (hover:none){.inbox-act{opacity:.85}.inbox-pin,.inbox-items.home-list[data-view="list"] .inbox-pin{opacity:.7}}
@media (prefers-color-scheme: dark){
.inbox-row.is-pinned .inbox-pin{background:#524414;color:#ffe58f;border-color:#ffe58f}
.badge.needs{background:#7c4a1d;color:#ffe4c4;border-color:#ffd6a5}
.home-search:focus-within{box-shadow:0 0 0 3px color-mix(in srgb,var(--pkd) 28%,transparent)}
.home-tool-btn.is-active,.home-tool-btn.is-active:hover{background:#47203a;color:#ffd4f1}
.home-pop{box-shadow:0 12px 32px rgba(0,0,0,.5)}
.home-opt:has(input:checked){background:#321b2b}
.home-tip{background:#232323;color:#f2f2f2;border:1px solid #3a3a3a;box-shadow:0 8px 24px rgba(0,0,0,.45)}
#home-needs .home-list{border-color:color-mix(in srgb,var(--pkd) 38%,var(--line));border-left-color:var(--pkd);
box-shadow:0 2px 14px rgba(0,0,0,.3)}
.inbox-items.home-list[data-view="list"] .badge{background:#47203a;color:#ffd4f1}
.inbox-items.home-list[data-view="list"] .badge.warn{background:#423410;color:#ffe58f}
.inbox-items.home-list[data-view="list"] .badge.quiet{background:transparent;color:var(--muted)}
.inbox-items.home-list[data-view="list"] .inbox-row.is-pinned .inbox-pin{background:#3d3110;color:#ffe58f;border-color:transparent}}
@media (max-width:1000px){.inbox-items[data-view="grid"]{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media (max-width:640px){
body.dash main{padding:2px 16px 40px}
body.dash .top nav{gap:4px;flex-wrap:nowrap}.dash-who{display:none}
body.dash .top{padding:8px 16px 2px;flex-wrap:nowrap}
body.dash .brand{font-size:26px;min-height:40px}
.top nav a.dash-connect-btn{min-height:38px;padding:0 11px;margin-right:2px;font-size:.82rem}
.dash-head{margin:6px 0 10px;align-items:center;gap:8px;flex-wrap:nowrap}
.dash-head .hw{font-size:1.05rem;line-height:1.1}
.dash-head h1{font-size:1.5rem;white-space:nowrap}
.dash-create-btn{padding:0 13px;min-height:44px;font-size:.86rem;gap:5px}
.inbox-controls{gap:8px}
.inbox-search{flex:1 1 100%}
.inbox-search input{height:44px}
.inbox-right{width:100%;justify-content:space-between}
.inbox-sort{flex:1;min-width:0;height:44px}
.inbox-view{height:44px}
.inbox-view-btn{min-height:41px;padding:0 12px}
.inbox-filters{flex-wrap:nowrap;overflow-x:auto;padding-bottom:4px;margin-bottom:-4px;-webkit-overflow-scrolling:touch}
.inbox-pill{min-height:38px;flex:none}
.inbox-items[data-view="list"] .inbox-pin-form{padding:0 0 0 4px}
.inbox-pin{width:44px;height:44px}
.inbox-act-form{padding:0 4px 0 0}
.inbox-act{min-height:44px;min-width:44px;padding:4px 6px;font-size:.76rem;opacity:.9}
.inbox-items[data-view="list"] .inbox-link{flex-direction:column;align-items:stretch;gap:6px;padding:11px 12px 11px 4px}
.inbox-items[data-view="list"] .inbox-top{flex-wrap:wrap;gap:4px 6px}
.inbox-items[data-view="list"] .inbox-name{white-space:normal;display:-webkit-box;-webkit-line-clamp:2;
-webkit-box-orient:vertical;overflow:hidden;overflow-wrap:anywhere;flex:1 1 auto}
.inbox-items[data-view="list"] .inbox-side{justify-content:space-between;gap:8px}
.home-tabs{gap:20px;margin:0 0 12px}
.home-tabs a{min-height:44px;padding:8px 2px}
.home-search{margin:0 0 14px;padding:2px 3px 2px 0;gap:2px}
.home-search .inbox-search svg{left:11px}
.home-search .inbox-search input{height:44px;padding:0 4px 0 33px}
.home-search-tools{gap:0;padding-left:2px}
.home-pop-wrap{position:static}
.home-tool-btn{min-width:40px;height:44px;min-height:44px;padding:0}
.home-tool-val{display:none}
.home-tool-btn.is-active .home-tool-dot{display:block}
.home-pop{right:0;left:auto;width:min(260px,100%)}
.home-opt{min-height:42px;padding:8px 10px}
.home-pop-go{min-height:42px}
.home-search-go{height:44px;min-height:44px;padding:0 10px;font-size:.82rem}
.home-hint{display:none}
.home-sec{margin-top:20px}
.home-sec.is-empty{margin-top:12px}
#home-needs{margin-top:2px}
.home-toggle{min-height:38px;padding:6px 6px 6px 0}
.home-info{width:36px;height:36px;min-height:36px;margin:-4px 0;opacity:.72}
.home-body{margin-top:6px}
.inbox-items.home-list[data-view="list"] .inbox-row{display:grid;grid-template-columns:minmax(0,1fr) auto auto;
grid-template-rows:auto 44px;align-items:center}
.inbox-items.home-list[data-view="list"] .inbox-link{grid-column:1 / -1;grid-row:1 / 3;display:flex;
flex-direction:column;justify-content:space-between;align-items:stretch;gap:2px;padding:12px 14px 0 14px}
#home-needs .home-list .inbox-link{align-items:stretch;padding:13px 14px 0 14px}
#home-needs .home-list .inbox-side{padding-top:0}
.inbox-items.home-list[data-view="list"] .inbox-top{flex-wrap:nowrap;align-items:baseline;gap:6px;min-width:0}
.inbox-items.home-list[data-view="list"] .inbox-name{display:block;white-space:nowrap;overflow:hidden;
text-overflow:ellipsis;flex:0 1 auto;min-width:0}
.inbox-items.home-list[data-view="list"] .inbox-tags{flex:none;white-space:nowrap}
.inbox-items.home-list[data-view="list"] .inbox-preview{margin-top:4px;display:-webkit-box;-webkit-box-orient:vertical;
-webkit-line-clamp:2;overflow:hidden;white-space:normal}
.inbox-items.home-list[data-view="list"] .inbox-preview.needs-line{font-size:.9rem;line-height:1.45}
.inbox-items.home-list[data-view="list"] .inbox-author{max-width:8.5em}
.inbox-items.home-list[data-view="list"] .inbox-side{justify-content:flex-start;gap:8px;min-height:44px;
padding:0 116px 0 0;flex-wrap:nowrap;white-space:nowrap}
.inbox-items.home-list[data-view="list"] .inbox-arrow{display:none}
.inbox-items.home-list[data-view="list"] .inbox-pin-form,
#home-needs .home-list .inbox-pin-form{grid-column:2;grid-row:2;align-items:center;padding:0;z-index:2}
.inbox-items.home-list[data-view="list"] .inbox-act-form,
#home-needs .home-list .inbox-act-form{grid-column:3;grid-row:2;align-items:center;padding:0 6px 0 0;z-index:2}
.inbox-items.home-list[data-view="list"] .inbox-pin{width:44px;height:44px;opacity:.65}
.inbox-items.home-list[data-view="list"] .inbox-act{min-height:44px;min-width:44px;padding:0 10px;font-size:.78rem;opacity:.82}
.inbox-items[data-view="grid"]{grid-template-columns:minmax(0,1fr);gap:14px}
.inbox-items[data-view="grid"] .inbox-link{min-height:0}
.inbox-items[data-view="grid"] .inbox-pin-form{top:6px;right:6px}}
"""

PAGESHOW_JS = """
// A page restored from the back/forward cache would show old pins, counts and search text.
window.addEventListener('pageshow', function (ev) { if (ev.persisted) location.reload(); });
"""

ARROW = (
    '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'aria-hidden="true"><path d="M5 12h14M13 6l6 6-6 6"/></svg>'
)
PLUG = (
    '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" aria-hidden="true"><path d="M9 2v6M15 2v6M6 8h12v4a6 6 0 0 1-12 0zM12 18v4"/></svg>'
)
PIN_ICON = (
    '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M12 17v5"/><path d="M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16h14v-.76'
    'a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H8a2 2 0 0 0 0 4'
    ' 1 1 0 0 1 1 1z"/></svg>'
)
SEARCH_ICON = (
    '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>'
)
LIST_ICON = (
    '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" aria-hidden="true"><path d="M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01"/></svg>'
)
GRID_ICON = (
    '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/>'
    '<rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>'
)
FILTER_ICON = (
    '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M3 6h18M7 12h10M10 18h4"/></svg>'
)
SORT_ICON = (
    '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="m3 8 4-4 4 4M7 4v16M21 16l-4 4-4-4M17 20V4"/></svg>'
)
INFO_ICON = (
    '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<circle cx="12" cy="12" r="9"/><path d="M12 16v-4M12 8h.01"/></svg>'
)
CHEVRON_ICON = (
    '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" '
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m9 6 6 6-6 6"/></svg>'
)

HOME_JS = """
document.documentElement.classList.add('js');
(function () {
  var panel = document.getElementById('panel-home');
  if (!panel) return;

  panel.querySelectorAll('.home-toggle[aria-controls]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var body = document.getElementById(btn.getAttribute('aria-controls') || '');
      if (!body) return;
      var open = btn.getAttribute('aria-expanded') !== 'true';
      btn.setAttribute('aria-expanded', open ? 'true' : 'false');
      body.hidden = !open;
    });
  });

  var heads = Array.prototype.slice.call(panel.querySelectorAll('.home-head'));
  function closeTips(except) {
    heads.forEach(function (h) {
      if (h === except) return;
      h.classList.remove('tip-open');
      var info = h.querySelector('.home-info');
      if (info) info.setAttribute('aria-expanded', 'false');
    });
  }
  heads.forEach(function (head) {
    var info = head.querySelector('.home-info');
    if (info) {
      info.addEventListener('click', function (ev) {
        ev.stopPropagation();
        var open = !head.classList.contains('tip-open');
        closeTips(head);
        closePops();
        head.classList.remove('tip-dismissed');
        head.classList.toggle('tip-open', open);
        info.setAttribute('aria-expanded', open ? 'true' : 'false');
      });
    }
    head.addEventListener('mouseleave', function () { head.classList.remove('tip-dismissed'); });
    head.addEventListener('focusout', function (ev) {
      if (!head.contains(ev.relatedTarget)) {
        head.classList.remove('tip-dismissed');
      }
    });
  });

  var form = document.getElementById('home-search');
  var popBtns = form ? Array.prototype.slice.call(form.querySelectorAll('.home-tool-btn[aria-controls]')) : [];
  function closePops(exceptBtn) {
    popBtns.forEach(function (btn) {
      if (btn === exceptBtn) return;
      var pop = document.getElementById(btn.getAttribute('aria-controls') || '');
      btn.setAttribute('aria-expanded', 'false');
      if (pop) pop.hidden = true;
    });
  }
  function syncTools() {
    if (!form) return;
    var fIn = form.querySelector('input[name="filter"]:checked');
    var sIn = form.querySelector('input[name="sort"]:checked');
    var fVal = fIn ? fIn.value : 'all';
    var sVal = sIn ? sIn.value : 'recent';
    var fBtn = document.getElementById('home-filter-btn');
    var sBtn = document.getElementById('home-sort-btn');
    function paint(btn, active, base, checkedInput, resetKey) {
      if (!btn) return;
      var labelEl = checkedInput && checkedInput.parentElement && checkedInput.parentElement.querySelector('.home-opt-label');
      var text = active && labelEl ? labelEl.textContent : '';
      btn.classList.toggle('is-active', active);
      var valEl = btn.querySelector('.home-tool-val');
      if (valEl) valEl.textContent = text;
      var full = active && text ? base + ': ' + text : base;
      btn.setAttribute('aria-label', full);
      btn.title = full;
      var reset = form.querySelector('[data-reset="' + resetKey + '"]');
      if (reset) reset.hidden = !active;
    }
    paint(fBtn, fVal !== 'all', 'Filter rooms', fIn, 'filter');
    paint(sBtn, sVal !== 'recent', 'Sort rooms', sIn, 'sort');
    form.classList.toggle('has-criteria', fVal !== 'all' || sVal !== 'recent');
  }
  popBtns.forEach(function (btn) {
    btn.addEventListener('click', function (ev) {
      ev.stopPropagation();
      var pop = document.getElementById(btn.getAttribute('aria-controls') || '');
      if (!pop) return;
      var open = pop.hidden;
      closePops(btn);
      closeTips();
      pop.hidden = !open;
      btn.setAttribute('aria-expanded', open ? 'true' : 'false');
    });
  });
  if (form) {
    form.addEventListener('change', syncTools);
    form.querySelectorAll('[data-reset]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        var key = btn.getAttribute('data-reset');
        var def = key === 'filter' ? 'all' : 'recent';
        var inp = form.querySelector('input[name="' + key + '"][value="' + def + '"]');
        if (inp) { inp.checked = true; syncTools(); }
      });
    });
    var qInp = form.querySelector('input[type="search"]');
    if (qInp) qInp.addEventListener('focus', function () { closePops(); });
    syncTools();
  }

  document.addEventListener('click', function (ev) {
    if (!ev.target.closest || !ev.target.closest('.home-head')) closeTips();
    if (!ev.target.closest || !ev.target.closest('.home-pop-wrap')) closePops();
  });
  document.addEventListener('keydown', function (ev) {
    if (ev.key !== 'Escape') return;
    if (location.hash === '#new-room' || location.hash === '#connect') {
      location.hash = '';
      return;
    }
    var activePop = form && form.querySelector('.home-pop:not([hidden])');
    if (activePop) {
      var owner = form.querySelector('[aria-controls="' + activePop.id + '"]');
      closePops();
      if (owner && activePop.contains(document.activeElement)) owner.focus();
    }
    heads.forEach(function (h) {
      if (h.classList.contains('tip-open') || h.matches(':hover') || h.contains(document.activeElement)) {
        h.classList.remove('tip-open');
        h.classList.add('tip-dismissed');
        var info = h.querySelector('.home-info');
        if (info) info.setAttribute('aria-expanded', 'false');
      }
    });
  });
})();
"""

INBOX_JS = """
document.documentElement.classList.add('js');
(function () {
  var list = document.getElementById('inbox-items');
  if (!list) return;
  var search = document.getElementById('inbox-q');
  var clearBtn = document.getElementById('inbox-clear');
  var sortSel = document.getElementById('inbox-sort');
  var countEl = document.getElementById('inbox-count');
  var emptyBox = document.getElementById('inbox-empty');
  var emptyTitle = document.getElementById('inbox-empty-title');
  var emptyText = document.getElementById('inbox-empty-text');
  var resetBtn = document.getElementById('inbox-reset');
  var needsHint = document.getElementById('inbox-needs-hint');
  var filterBtns = Array.prototype.slice.call(document.querySelectorAll('.inbox-pill[data-filter]'));
  var viewBtns = Array.prototype.slice.call(document.querySelectorAll('.inbox-view-btn[data-view-btn]'));
  var rows = Array.prototype.slice.call(list.querySelectorAll('li.inbox-row'));
  var state = {
    filter: list.getAttribute('data-active-filter') || 'all',
    sort: list.getAttribute('data-active-sort') || 'recent',
    q: search ? search.value : '',
    view: list.getAttribute('data-view') || 'list'
  };
  var hasViewParam = new URLSearchParams(location.search).has('view');
  if (!hasViewParam) {
    try {
      var saved = localStorage.getItem('rooms_inbox_view');
      if (saved === 'list' || saved === 'grid') state.view = saved;
    } catch (_) {}
  }

  function num(el, attr) { return parseInt(el.getAttribute(attr) || '0', 10) || 0; }
  function flag(el, attr) { return el.getAttribute(attr) === '1'; }
  function nameOf(el) { return (el.getAttribute('data-name') || '').toLowerCase(); }
  function idOf(el) { return el.getAttribute('data-room') || ''; }

  function matchesFilter(el, f, needle) {
    var archived = flag(el, 'data-archived');
    if (f === 'archived') return archived;
    // Archived rooms stay out of the list unless searched for, or they need you.
    if (archived && !needle && !(f === 'needs_you' && flag(el, 'data-needs-you'))) return false;
    if (f === 'unread') return num(el, 'data-unread') > 0;
    if (f === 'needs_you') return flag(el, 'data-needs-you');
    if (f === 'pinned') return flag(el, 'data-pinned');
    if (f === 'paused') return flag(el, 'data-paused');
    return true;
  }

  function compareRows(a, b) {
    var pa = flag(a, 'data-pinned') ? 1 : 0;
    var pb = flag(b, 'data-pinned') ? 1 : 0;
    if (pa !== pb) return pb - pa;
    if (state.sort === 'created') {
      var dc = num(b, 'data-created') - num(a, 'data-created');
      if (dc) return dc;
    } else if (state.sort === 'name') {
      var dn = nameOf(a).localeCompare(nameOf(b));
      if (dn) return dn;
    } else if (state.sort === 'unread') {
      var du = num(b, 'data-unread') - num(a, 'data-unread');
      if (du) return du;
      var da = num(b, 'data-activity') - num(a, 'data-activity');
      if (da) return da;
      var di = num(b, 'data-last-id') - num(a, 'data-last-id');
      if (di) return di;
    } else {
      var da2 = num(b, 'data-activity') - num(a, 'data-activity');
      if (da2) return da2;
      var di2 = num(b, 'data-last-id') - num(a, 'data-last-id');
      if (di2) return di2;
      var dc2 = num(b, 'data-created') - num(a, 'data-created');
      if (dc2) return dc2;
    }
    var cmp = nameOf(a).localeCompare(nameOf(b));
    return cmp || idOf(a).localeCompare(idOf(b));
  }

  function updateCounts() {
    var totals = {all: 0, unread: 0, needs_you: 0, pinned: 0, paused: 0, archived: 0};
    rows.forEach(function (r) {
      if (flag(r, 'data-needs-you')) totals.needs_you++;
      if (flag(r, 'data-archived')) { totals.archived++; return; }
      totals.all++;
      if (num(r, 'data-unread') > 0) totals.unread++;
      if (flag(r, 'data-pinned')) totals.pinned++;
      if (flag(r, 'data-paused')) totals.paused++;
    });
    filterBtns.forEach(function (btn) {
      var key = btn.getAttribute('data-filter');
      var ct = btn.querySelector('.ct');
      if (ct && key in totals) ct.textContent = String(totals[key]);
      var on = key === state.filter;
      btn.classList.toggle('active', on);
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
  }

  function syncUrl() {
    if (!window.history || !history.replaceState) return;
    var p = new URLSearchParams();
    p.set('tab', 'all');
    if (state.filter !== 'all') p.set('filter', state.filter);
    if (state.sort !== 'recent') p.set('sort', state.sort);
    if (state.q.trim()) p.set('q', state.q.trim());
    if (state.view !== 'list') p.set('view', state.view);
    var qs = p.toString();
    var target = location.pathname + (qs ? '?' + qs : '') + location.hash;
    history.replaceState(null, '', target);
    rows.forEach(function (r) {
      Array.prototype.forEach.call(r.querySelectorAll('input[name="next"]'), function (nextInput) {
        nextInput.value = location.pathname + '?' + qs;
      });
    });
  }

  function emptyMessage(needle) {
    var labels = {all: '', unread: 'unread', needs_you: 'needs-you', pinned: 'pinned', paused: 'paused', archived: 'archived'};
    if (needle && state.filter !== 'all') {
      return {
        title: 'no matching rooms',
        text: 'No ' + labels[state.filter] + ' rooms match "' + needle + '".'
      };
    }
    if (needle) {
      return {title: 'no matching rooms', text: 'No rooms match "' + needle + '".'};
    }
    if (state.filter === 'unread') {
      return {title: 'all caught up', text: 'No unread rooms right now.'};
    }
    if (state.filter === 'needs_you') {
      return {
        title: 'nothing waiting on you',
        text: 'Rooms show up here when one of your agents asks for you or an unread message @mentions you.'
      };
    }
    if (state.filter === 'pinned') {
      return {title: 'no pinned rooms', text: 'Pin any room with the pin icon to keep it at the top.'};
    }
    if (state.filter === 'paused') {
      return {title: 'no paused rooms', text: 'All of your rooms are active right now.'};
    }
    if (state.filter === 'archived') {
      return {
        title: 'nothing archived',
        text: 'Archive rooms you are done with. They leave Home and this list, and you can restore them here.'
      };
    }
    return {title: 'nothing here yet', text: 'No rooms yet. Create one, or open an invite link someone sent you.'};
  }

  function apply() {
    list.setAttribute('data-view', state.view);
    list.setAttribute('data-active-filter', state.filter);
    list.setAttribute('data-active-sort', state.sort);
    viewBtns.forEach(function (btn) {
      var on = btn.getAttribute('data-view-btn') === state.view;
      btn.classList.toggle('active', on);
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    if (needsHint) needsHint.hidden = state.filter !== 'needs_you';
    if (clearBtn) clearBtn.hidden = !state.q;
    rows.sort(compareRows);
    var needle = state.q.trim().toLowerCase();
    var shown = 0;
    rows.forEach(function (r) {
      var ok = matchesFilter(r, state.filter, needle) && (!needle || nameOf(r).indexOf(needle) !== -1);
      r.hidden = !ok;
      if (ok) shown++;
      list.appendChild(r);
    });
    updateCounts();
    if (countEl) {
      var live = rows.filter(function (r) { return !flag(r, 'data-archived'); }).length;
      if (!rows.length) {
        countEl.textContent = '';
      } else if (state.filter === 'all' && !needle) {
        countEl.textContent = String(live);
      } else {
        countEl.textContent = shown + ' of ' + rows.length;
      }
    }
    list.hidden = shown === 0;
    if (emptyBox) {
      emptyBox.hidden = shown > 0;
      if (shown === 0) {
        var msg = emptyMessage(state.q.trim());
        if (emptyTitle) emptyTitle.textContent = msg.title;
        if (emptyText) emptyText.textContent = msg.text;
        if (resetBtn) resetBtn.hidden = !(state.filter !== 'all' || needle);
      }
    }
    syncUrl();
  }

  if (search) {
    search.addEventListener('input', function () {
      state.q = search.value;
      apply();
    });
  }
  if (clearBtn && search) {
    clearBtn.addEventListener('click', function () {
      search.value = '';
      state.q = '';
      apply();
      search.focus();
    });
  }
  if (sortSel) {
    sortSel.addEventListener('change', function () {
      state.sort = sortSel.value;
      apply();
    });
  }
  filterBtns.forEach(function (btn) {
    btn.addEventListener('click', function (ev) {
      ev.preventDefault();
      state.filter = btn.getAttribute('data-filter') || 'all';
      apply();
    });
  });
  viewBtns.forEach(function (btn) {
    btn.addEventListener('click', function (ev) {
      ev.preventDefault();
      state.view = btn.getAttribute('data-view-btn') || 'list';
      try { localStorage.setItem('rooms_inbox_view', state.view); } catch (_) {}
      apply();
    });
  });
  var inboxForm = document.getElementById('inbox-form');
  if (inboxForm) {
    inboxForm.addEventListener('submit', function (ev) { ev.preventDefault(); apply(); });
  }
  if (resetBtn) {
    resetBtn.addEventListener('click', function (ev) {
      ev.preventDefault();
      state.filter = 'all';
      state.q = '';
      if (search) search.value = '';
      apply();
    });
  }

  rows.forEach(function (row) {
    var form = row.querySelector('form.inbox-pin-form');
    var btn = form && form.querySelector('button.inbox-pin');
    if (!form || !btn) return;
    form.addEventListener('submit', function (ev) {
      ev.preventDefault();
      btn.disabled = true;
      var body = new URLSearchParams(new FormData(form));
      fetch(form.action, {
        method: 'POST',
        body: body,
        credentials: 'same-origin',
        headers: {'Accept': 'application/json'}
      })
        .then(function (r) {
          if (!r.ok) throw new Error('pin failed');
          return r.json();
        })
        .then(function (data) {
          var pinned = !!data.pinned;
          var rname = row.getAttribute('data-name') || 'room';
          row.setAttribute('data-pinned', pinned ? '1' : '0');
          row.classList.toggle('is-pinned', pinned);
          btn.setAttribute('aria-pressed', pinned ? 'true' : 'false');
          btn.setAttribute('aria-label', (pinned ? 'Unpin ' : 'Pin ') + rname);
          btn.title = pinned ? 'Unpin room' : 'Pin room';
          apply();
        })
        .catch(function () { form.submit(); })
        .finally(function () { btn.disabled = false; });
    });
  });

  // Format timestamps with reader's local timezone in tooltip.
  list.querySelectorAll('time[data-ts]').forEach(function (t) {
    var d = new Date(parseInt(t.getAttribute('data-ts') || '0', 10) * 1000);
    if (!isNaN(d)) {
      var prefix = t.getAttribute('data-empty') === '1' ? 'Created ' : '';
      t.title = prefix + d.toLocaleString(undefined, {
        month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit'
      });
    }
  });

  // Escape closes #new-room or #connect modal; opening #new-room focuses name.
  document.addEventListener('keydown', function (ev) {
    if (ev.key === 'Escape' && (location.hash === '#new-room' || location.hash === '#connect')) {
      location.hash = '';
    }
  });
  window.addEventListener('hashchange', function () {
    if (location.hash === '#new-room') {
      var inp = document.getElementById('name');
      if (inp) inp.focus();
    }
  });

  apply();
})();
"""

ROOM_JS = """
document.documentElement.classList.add('js');
(function () {
  var panel = document.getElementById('room-panel');
  if (!panel) return;
  function show(open) {
    panel.classList.toggle('open', open);
    if (open) { var h = panel.querySelector('h2'); if (h) h.focus(); }
  }
  document.querySelectorAll('a[href="#room-panel"]').forEach(function (a) {
    a.addEventListener('click', function (ev) { ev.preventDefault(); show(true); });
  });
  document.querySelectorAll('[data-close]').forEach(function (a) {
    a.addEventListener('click', function (ev) { ev.preventDefault(); show(false); });
  });
  document.addEventListener('keydown', function (ev) { if (ev.key === 'Escape') show(false); });
  if (location.hash === '#room-panel') show(true);
  var first = panel.querySelector('#summary .behind a');
  if (first) first.addEventListener('click', function () { show(false); });
  document.querySelectorAll('select[data-autosubmit]').forEach(function (s) {
    s.addEventListener('change', function () { if (s.value !== '') s.form.submit(); });
  });
})();
(function () {
  function copyText(btn, text) {
    var label = btn.textContent;
    navigator.clipboard.writeText(text).then(function () {
      btn.textContent = 'Copied';
      setTimeout(function () { btn.textContent = label; }, 1500);
    });
  }
  document.querySelectorAll('.copy-prompt').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var pre = btn.parentElement.querySelector('.prompt-text');
      if (pre) copyText(btn, pre.textContent);
    });
  });
  document.querySelectorAll('.copy-link').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var code = btn.parentElement.querySelector('code');
      if (code) copyText(btn, code.textContent);
    });
  });
})();
(function () {
  var list = document.getElementById('messages');
  if (!list) return;
  var room = list.getAttribute('data-room');
  var me = list.getAttribute('data-me');
  var last = parseInt(list.getAttribute('data-last') || '0', 10);
  var empty = document.getElementById('empty');
  var form = document.getElementById('composer');
  var thread = document.getElementById('thread');
  var replying = document.getElementById('replying');
  var replyingTo = document.getElementById('replying-to');
  var text = form ? form.querySelector('textarea') : null;
  var sendId = form.querySelector('[name="send_id"]');
  var sendButton = form.querySelector('button[type="submit"]');
  var draftKey = 'rooms:draft:' + JSON.stringify([form.getAttribute('data-user'), room]);
  var pending = false;
  var draft = null;
  function readDraft() {
    try { return JSON.parse(sessionStorage.getItem(draftKey)); }
    catch (err) { return draft; }
  }
  function writeDraft(value) {
    draft = value;
    try {
      if (value) sessionStorage.setItem(draftKey, JSON.stringify(value));
      else sessionStorage.removeItem(draftKey);
    } catch (err) { /* The composer still works if browser storage is disabled. */ }
  }
  function newSendId() {
    return Array.from(crypto.getRandomValues(new Uint8Array(16)), function (byte) {
      return byte.toString(16).padStart(2, '0');
    }).join('');
  }
  function saveDraft(attempted) {
    var changed = draft && (draft.body !== text.value || draft.thread !== thread.value);
    if (changed) sendId.value = newSendId();
    writeDraft({
      body: text.value,
      thread: thread.value,
      sendId: sendId.value,
      attempted: attempted === true || Boolean(draft && draft.attempted && !changed)
    });
  }
  function showReply() {
    replying.hidden = !thread.value;
    var root = document.getElementById('m' + thread.value);
    var author = root && root.querySelector('.author');
    replyingTo.textContent = author ? author.textContent : 'thread #' + thread.value;
  }
  function restoreDraft() {
    draft = readDraft();
    text.value = draft ? draft.body : '';
    thread.value = draft ? draft.thread : '';
    sendId.value = draft ? draft.sendId : newSendId();
    pending = false;
    sendButton.disabled = false;
    showReply();
    fit();
  }
  var url = new URL(location.href);
  var sent = url.searchParams.get('sent');
  if (sent) {
    var saved = readDraft();
    if (saved && sent === saved.sendId && saved.attempted) writeDraft(null);
    url.searchParams.delete('sent');
    history.replaceState(history.state, '', url);
  }
  restoreDraft();
  // Browsers can restore form values when navigating back, even without a cached page.
  window.addEventListener('pageshow', function () { setTimeout(restoreDraft, 0); });
  form.addEventListener('submit', function (ev) {
    if (pending) { ev.preventDefault(); return; }
    if (!text.value.trim()) { ev.preventDefault(); return; }
    pending = true;
    saveDraft(true);
    sendButton.disabled = true;
  });
  var lastDay = null;
  function el(tag, cls, value) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (value !== undefined) n.textContent = value;
    return n;
  }
  function pad(n) { return n < 10 ? '0' + n : String(n); }
  function dayKey(d) { return d.getFullYear() + '-' + d.getMonth() + '-' + d.getDate(); }
  function dayLabel(d) {
    var today = new Date();
    var yesterday = new Date();
    yesterday.setDate(today.getDate() - 1);
    if (dayKey(d) === dayKey(today)) return 'Today';
    if (dayKey(d) === dayKey(yesterday)) return 'Yesterday';
    return d.toLocaleDateString(undefined, {weekday: 'short', month: 'short', day: 'numeric'});
  }
  function separator(d, before) {
    if (isNaN(d)) return;
    var key = dayKey(d);
    if (key === lastDay) return;
    lastDay = key;
    var li = el('li', 'day', dayLabel(d));
    li.setAttribute('role', 'presentation');
    list.insertBefore(li, before || null);
  }
  function initials(name) {
    var w = name.split(/[\\s\\-_.]+/).filter(Boolean);
    return (w.length > 1 ? w[0].charAt(0) + w[1].charAt(0) : name.slice(0, 2)).toUpperCase();
  }
  function who(m) {
    var author = String(m.author), agent = null, person = author;
    var cut = author.indexOf(' \\u00b7 ');
    if (m.kind === 'agent' && cut >= 0) { agent = author.slice(0, cut); person = author.slice(cut + 3); }
    var name = person.replace(/ #[0-9a-f]{4}$/, '');
    var mine = person === me;
    if (agent) return {name: agent, sub: mine ? 'your agent' : name.split(' ')[0] + "'s agent", agent: true};
    return {name: name, sub: mine ? 'you' : '', agent: false};
  }
  // Same as render_body on the server: text nodes plus ``` blocks as <pre><code>, built with textContent only.
  function body(text) {
    var div = el('div', 'body');
    var re = /```[^\\n`]*\\n([\\s\\S]*?)\\n?```[ \\t]*(?:\\n|$)/g;
    var pos = 0, m;
    while ((m = re.exec(text)) !== null) {
      var before = text.slice(pos, m.index);
      if (before.slice(-1) === '\\n') before = before.slice(0, -1);
      div.appendChild(document.createTextNode(before));
      var pre = document.createElement('pre');
      pre.appendChild(el('code', '', m[1]));
      div.appendChild(pre);
      pos = re.lastIndex;
    }
    div.appendChild(document.createTextNode(text.slice(pos)));
    return div;
  }
  function quote(t) {
    var a = el('a', 'quote');
    a.href = '#m' + t;
    var parent = document.getElementById('m' + t);
    var au = parent && parent.querySelector('.author');
    var bd = parent && parent.querySelector('.body');
    if (au && bd) {
      var snip = bd.textContent.replace(/\\s+/g, ' ').trim();
      a.textContent = '\\u21b3 ' + au.textContent + ': ' + (snip.length > 90 ? snip.slice(0, 90) + '\\u2026' : snip);
    } else {
      a.textContent = '\\u21b3 reply to #' + t;
    }
    return a;
  }
  function add(m) {
    if (document.getElementById('m' + m.id)) return;
    var d = new Date(m.at);
    separator(d);
    if (m.kind === 'system') {
      var note = el('li', 'msg system');
      note.id = 'm' + m.id;
      note.setAttribute('data-at', String(m.at || ''));
      note.appendChild(el('div', 'body', String(m.body)));
      list.appendChild(note);
      if (empty) { empty.remove(); empty = null; }
      return;
    }
    var w = who(m);
    var li = el('li', 'msg ' + (m.kind === 'agent' ? 'agent' : 'human') + (m.checkin ? ' checkin' : ''));
    li.id = 'm' + m.id;
    li.setAttribute('data-at', String(m.at || ''));
    var av = el('span', 'av' + (w.agent ? '' : ' h'), initials(w.name));
    av.setAttribute('aria-hidden', 'true');
    li.appendChild(av);
    var main = el('div', 'mb');
    var meta = el('div', 'meta');
    var au = el('span', 'author', w.name);
    au.title = String(m.author);
    meta.appendChild(au);
    if (w.sub) meta.appendChild(el('span', '', w.sub));
    var ts = el('a', 'ts');
    ts.href = '#m' + m.id;
    var t = el('time', '', isNaN(d) ? '' : pad(d.getHours()) + ':' + pad(d.getMinutes()));
    t.setAttribute('datetime', String(m.at || ''));
    ts.appendChild(t);
    meta.appendChild(ts);
    var rb = el('button', 'link reply', 'Reply');
    rb.type = 'button';
    rb.setAttribute('data-reply', String(m.thread || m.id));  // threads are flat: reply to the root
    meta.appendChild(rb);
    main.appendChild(meta);
    if (m.thread) main.appendChild(quote(m.thread));
    main.appendChild(body(String(m.body)));
    li.appendChild(main);
    list.appendChild(li);
    if (empty) { empty.remove(); empty = null; }
  }
  // Server times are UTC; show them in the reader's own time and days.
  list.querySelectorAll('li.day').forEach(function (li) { li.remove(); });
  list.querySelectorAll('li.msg').forEach(function (li) {
    var d = new Date(li.getAttribute('data-at'));
    separator(d, li);
    var t = li.querySelector('time');
    if (t && !isNaN(d)) t.textContent = pad(d.getHours()) + ':' + pad(d.getMinutes());
  });
  // Agents at work leave many small notes. A run of four or more becomes one line that opens.
  function foldNotes() {
    var run = [];
    var keep = list.getAttribute('data-unread-from');
    function close() {
      var head = run.length ? run[0].previousElementSibling : null;
      var button = head && head.classList.contains('notes') ? head.firstChild : null;
      if (run.length >= 4) {
        if (!button) {
          var li = el('li', 'notes');
          button = el('button', 'link');
          button.type = 'button';
          button.setAttribute('aria-expanded', 'false');
          li.appendChild(button);
          list.insertBefore(li, run[0]);
        }
        var open = button.getAttribute('aria-expanded') === 'true';
        run.forEach(function (n) { n.classList.toggle('fold', !open); });
        button.textContent = (open ? 'Hide ' : 'Show ') + run.length + ' work notes';
      }
      run = [];
    }
    Array.prototype.slice.call(list.children).forEach(function (n) {
      if (n.classList.contains('notes')) return;
      if (n.classList.contains('system') && n.id !== 'm' + keep) run.push(n);
      else close();
    });
    close();
  }
  list.addEventListener('click', function (ev) {
    var b = ev.target.closest('.notes button');
    if (!b) return;
    b.setAttribute('aria-expanded', b.getAttribute('aria-expanded') === 'true' ? 'false' : 'true');
    foldNotes();
  });
  foldNotes();
  function cancelReply() {
    if (!thread) return;
    thread.value = '';
    showReply();
    saveDraft();
  }
  list.addEventListener('click', function (ev) {
    var b = ev.target.closest('[data-reply]');
    if (!b || !thread) return;
    thread.value = b.getAttribute('data-reply');
    showReply();
    saveDraft();
    text.focus();
  });
  var cancel = document.getElementById('reply-cancel');
  if (cancel) cancel.addEventListener('click', cancelReply);
  if (text && window.matchMedia('(min-width: 641px)').matches) {
    text.placeholder = 'Message the room. @name to mention.';
  }
  var rules = document.querySelector('.rules');
  if (rules) rules.addEventListener('click', function () { rules.classList.toggle('open'); });
  function fit() { text.style.height = 'auto'; text.style.height = text.scrollHeight + 'px'; }
  if (text) {
    text.addEventListener('input', function () { saveDraft(); fit(); });
    text.addEventListener('keydown', function (ev) {
      if (ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing) {
        ev.preventDefault();
        if (text.value.trim()) form.requestSubmit();
      }
      if (ev.key === 'Escape') cancelReply();
    });
    fit();
  }
  function nearBottom() {
    return window.innerHeight + window.scrollY > document.documentElement.scrollHeight - 160;
  }
  if (!/^#m\\d+$/.test(location.hash) && !list.getAttribute('data-unread-from')) {
    window.scrollTo(0, document.documentElement.scrollHeight);
  }
  var summary = document.getElementById('summary');
  var summaryStatus = summary.querySelector('.behind');
  var summaryVersion = summaryStatus.getAttribute('data-version');
  function showSummary(s) {
    if (!s) return;
    if (s.content) {
      summary.querySelectorAll('[data-summary-part]').forEach(function (part) {
        var value = s.content[part.getAttribute('data-summary-part')];
        part.textContent = value || 'Nothing yet.';
        part.classList.toggle('muted', !value);
      });
      summary.querySelector('.summary-updated').textContent = s.content.updated;
      summary.querySelector('.summary-empty').hidden = true;
      summary.querySelector('.summary-content').hidden = false;
      summaryVersion = String(s.version);
      summaryStatus.setAttribute('data-version', summaryVersion);
    }
    var status = summaryStatus.querySelector('[role=status]');
    if (status.textContent !== s.note) status.textContent = s.note;
    var link = summaryStatus.querySelector('a');
    var showLink = !!s.first && !!document.getElementById('m' + s.first);
    if (!showLink && document.activeElement === link) {
      summary.querySelector('.summary-content a').focus();
    }
    link.href = '#m' + (s.first || 0);
    link.hidden = !showLink;
    summaryStatus.classList.toggle('on', !!s.note);
  }
  var roomPath = '/r/' + encodeURIComponent(room);
  var pauseStatus = document.getElementById('pause-status');
  var pauseReason = document.getElementById('pause-reason');
  var pauseForm = document.getElementById('pause-form');
  var pauseButton = pauseForm.querySelector('button');
  function updatePause(paused, reason) {
    var label = paused ? 'Resume' : 'Pause agents';
    pauseStatus.hidden = !paused;
    if (pauseReason.textContent !== reason) pauseReason.textContent = reason;
    if (pauseButton.textContent !== label) {
      pauseForm.action = roomPath + (paused ? '/resume' : '/pause');
      pauseButton.className = paused ? 'sm' : 'link';
      pauseButton.textContent = label;
    }
  }
  function poll() {
    fetch(roomPath + '/poll?after=' + last + '&summary_version=' + summaryVersion,
          {credentials: 'same-origin', headers: {'Accept': 'application/json'}})
      .then(function (r) {
        if (r.status === 401 || r.status === 404) throw new Error('stop');
        if (!r.ok) throw new Error('retry');
        return r.json();
      })
      .then(function (d) {
        var stick = nearBottom();
        updatePause(d.paused, d.paused_reason || '');
        (d.messages || []).forEach(function (m) { add(m); if (m.id > last) last = m.id; });
        showSummary(d.summary);
        foldNotes();
        if (stick) window.scrollTo(0, document.documentElement.scrollHeight);
        setTimeout(poll, 50);
      })
      .catch(function (e) { if (e.message !== 'stop') setTimeout(poll, 3000); });
  }
  poll();
})();
(function () {
  var list = document.getElementById('messages');
  var rail = document.getElementById('timeline');
  var marks = rail && rail.querySelector('.rail-marks');
  var win = rail && rail.querySelector('.rail-win');
  var handle = rail && rail.querySelector('.rail-handle');
  var unreadDot = rail && rail.querySelector('.rail-unread');
  var ghost = rail && rail.querySelector('.rail-ghost');
  var tip = rail && rail.querySelector('.rail-tip');
  var jump = document.getElementById('timeline-new');
  if (!list || !rail || !marks || !win || !handle || !unreadDot || !ghost || !tip) return;

  var unreadFrom = parseInt(list.getAttribute('data-unread-from') || '0', 10) || 0;
  var liveFrom = 0;
  var dragging = false;
  var grabOffset = 0;
  var hoverY = null;
  var scheduled = 0;
  var lastCount = 0;

  function pad(n) { return n < 10 ? '0' + n : String(n); }
  function msgs() { return Array.prototype.slice.call(list.querySelectorAll('li.msg:not(.fold)')); }
  function msgId(el) { return parseInt((el.id || '').replace(/^m/, ''), 10) || 0; }
  function atOf(el) { return new Date(el.getAttribute('data-at') || ''); }
  function docH() { return Math.max(document.documentElement.scrollHeight, 1); }
  function yOf(el, h, sh) { return ((el.getBoundingClientRect().top + window.scrollY) / sh) * h; }
  function marker() { return unreadFrom || liveFrom; }
  function el(tag, cls) { var n = document.createElement(tag); if (cls) n.className = cls; return n; }
  function dayStamp(d) {
    if (isNaN(d)) return '';
    return d.toLocaleDateString(undefined, {weekday: 'short'}) + ' ' + d.getDate();
  }
  function handleStamp(d) {
    if (isNaN(d)) return '';
    return d.toLocaleDateString(undefined, {weekday: 'short'}) + ' ' + pad(d.getHours()) + ':' + pad(d.getMinutes());
  }
  function firstVisible() {
    var items = msgs();
    for (var i = 0; i < items.length; i++) {
      if (items[i].getBoundingClientRect().bottom > 80) return items[i];
    }
    return items[0] || null;
  }
  function messageAtY(y, h, sh) {
    var items = msgs();
    var best = items[0] || null;
    for (var i = 0; i < items.length; i++) {
      if (yOf(items[i], h, sh) <= y) best = items[i];
      else break;
    }
    return best;
  }

  function buildMarks() {
    var items = msgs();
    if (!items.length) {
      rail.hidden = true;
      if (jump) jump.hidden = true;
      return;
    }
    rail.hidden = false;
    var h = Math.max(rail.clientHeight, 1);
    var sh = docH();
    marks.replaceChildren();
    marks.appendChild(el('div', 'rail-line'));
    var lastDay = '', lastHour = -1;
    items.forEach(function (item) {
      var d = atOf(item);
      if (isNaN(d)) return;
      var y = yOf(item, h, sh);
      var day = d.getFullYear() + '-' + d.getMonth() + '-' + d.getDate();
      var hour = d.getHours();
      if (day !== lastDay) {
        lastDay = day;
        lastHour = hour;
        var row = el('div', 'rail-day');
        row.style.top = (y - 8) + 'px';
        row.appendChild(document.createElement('i'));
        var b = document.createElement('b');
        b.textContent = dayStamp(d);
        row.appendChild(b);
        marks.appendChild(row);
        return;
      }
      if (hour !== lastHour) {
        lastHour = hour;
        var tick = el('div', 'rail-tick');
        tick.style.top = y + 'px';
        marks.appendChild(tick);
        if (hour % 3 === 0) {
          var lab = el('div', 'rail-hour');
          lab.style.top = (y - 5) + 'px';
          lab.textContent = pad(hour) + ':00';
          marks.appendChild(lab);
        }
      }
    });
    paint();
  }

  function paint() {
    if (rail.hidden) return;
    var items = msgs();
    if (!items.length) return;
    var h = Math.max(rail.clientHeight, 1);
    var sh = docH();
    var vh = window.innerHeight;
    var a = (window.scrollY / sh) * h;
    var b = ((window.scrollY + vh) / sh) * h;
    var winH = Math.max(b - a, 16);
    win.hidden = false;
    win.style.top = a + 'px';
    win.style.height = winH + 'px';
    var cur = firstVisible();
    handle.hidden = !cur;
    if (cur) {
      handle.style.top = (a + winH / 2) + 'px';
      handle.textContent = handleStamp(atOf(cur));
    }
    var startEl = marker() ? document.getElementById('m' + marker()) : null;
    unreadDot.hidden = !startEl;
    if (startEl) unreadDot.style.top = (yOf(startEl, h, sh) - 4) + 'px';
    if (hoverY !== null) showTip(hoverY, h, sh);
    updateJump();
  }

  function updateJump() {
    if (!jump) return;
    var start = marker();
    if (!start) { jump.hidden = true; return; }
    var below = msgs().filter(function (item) {
      return msgId(item) >= start && item.getBoundingClientRect().top > window.innerHeight - 80;
    });
    if (!below.length) { jump.hidden = true; return; }
    jump.hidden = false;
    jump.textContent = below.length + ' new ↓';
  }

  function showTip(y, h, sh) {
    var item = messageAtY(y, h, sh);
    if (!item) { hideTip(); return; }
    ghost.hidden = false;
    ghost.style.top = y + 'px';
    var author = item.querySelector('.author');
    var body = item.querySelector('.body');
    var who = author ? author.textContent : (item.classList.contains('system') ? 'Rooms' : '');
    var preview = body ? body.textContent.replace(/\\s+/g, ' ').trim() : '';
    tip.hidden = false;
    tip.replaceChildren();
    var w = el('div', 'w');
    w.appendChild(document.createTextNode(who));
    var t = document.createElement('span');
    t.textContent = handleStamp(atOf(item));
    w.appendChild(t);
    tip.appendChild(w);
    var p = el('div', 'p');
    p.textContent = preview;
    tip.appendChild(p);
    tip.style.top = y + 'px';
  }

  function hideTip() {
    hoverY = null;
    ghost.hidden = true;
    tip.hidden = true;
  }

  function scrollToFrac(frac) {
    var sh = docH();
    var max = Math.max(0, sh - window.innerHeight);
    window.scrollTo(0, Math.min(max, Math.max(0, frac * sh)));
  }

  function yFromEvent(ev) {
    var rect = rail.getBoundingClientRect();
    return Math.min(rect.height, Math.max(0, ev.clientY - rect.top));
  }

  rail.addEventListener('pointerdown', function (ev) {
    if (ev.button !== 0) return;
    ev.preventDefault();
    rail.setPointerCapture(ev.pointerId);
    dragging = true;
    rail.classList.add('dragging');
    var y = yFromEvent(ev);
    var winTop = parseFloat(win.style.top) || 0;
    var onWin = ev.target === win || (y >= winTop && y <= winTop + win.offsetHeight);
    grabOffset = onWin ? (y - winTop) : ((win.offsetHeight || 16) / 2);
    scrollToFrac((y - grabOffset) / Math.max(rail.getBoundingClientRect().height, 1));
    hoverY = y;
    paint();
  });
  rail.addEventListener('pointermove', function (ev) {
    var y = yFromEvent(ev);
    hoverY = y;
    if (dragging) {
      ev.preventDefault();
      scrollToFrac((y - grabOffset) / Math.max(rail.getBoundingClientRect().height, 1));
    } else {
      showTip(y, Math.max(rail.clientHeight, 1), docH());
    }
  });
  function endDrag() {
    dragging = false;
    rail.classList.remove('dragging');
  }
  rail.addEventListener('pointerup', endDrag);
  rail.addEventListener('pointercancel', endDrag);
  rail.addEventListener('pointerleave', function () { if (!dragging) hideTip(); });

  if (jump) {
    jump.addEventListener('click', function () {
      var start = marker();
      var target = start && document.getElementById('m' + start);
      if (target && target.getBoundingClientRect().top > 80) {
        target.scrollIntoView({block: 'start'});
      } else {
        window.scrollTo(0, docH());
      }
    });
  }

  function schedule(rebuild) {
    if (scheduled) return;
    scheduled = requestAnimationFrame(function () {
      scheduled = 0;
      if (rebuild) buildMarks();
      else paint();
    });
  }

  window.addEventListener('scroll', function () { schedule(false); }, {passive: true});
  window.addEventListener('resize', function () { schedule(true); });

  new MutationObserver(function () {
    var n = msgs().length;
    if (n === lastCount) return;
    if (n > lastCount && lastCount > 0) {
      var near = window.innerHeight + window.scrollY > docH() - 160;
      if (!near && !liveFrom) {
        var items = msgs();
        liveFrom = msgId(items[lastCount] || items[items.length - 1]);
      }
    }
    lastCount = n;
    schedule(true);
  }).observe(list, {childList: true});

  lastCount = msgs().length;
  if (unreadFrom && document.getElementById('m' + unreadFrom) && !/^#m\\d+$/.test(location.hash)) {
    document.getElementById('m' + unreadFrom).scrollIntoView({block: 'start'});
  }
  buildMarks();
})();
"""


COPY_JS = """
document.querySelectorAll('button[data-copy]').forEach(function (b) {
  var label = b.querySelector('span') || b;
  var original = label.textContent;
  var timer;
  b.addEventListener('click', async function () {
    var pre = b.parentNode.querySelector('pre');
    if (!pre) return;
    clearTimeout(timer);
    try {
      await navigator.clipboard.writeText(pre.textContent);
      label.textContent = 'Copied';
    } catch {
      var range = document.createRange();
      range.selectNodeContents(pre);
      window.getSelection().removeAllRanges();
      window.getSelection().addRange(range);
      label.textContent = 'Copy manually';
    }
    timer = setTimeout(function () { label.textContent = original; }, 2000);
  });
});
"""


def e(value: Any) -> str:
    return escape("" if value is None else str(value), quote=True)


def codebox(text: str) -> str:
    """A command or link in a block that scrolls sideways instead of breaking words, with a Copy button.
    `text` is escaped here."""
    return (
        f'<div class="codebox"><pre class="cmd">{e(text)}</pre>'
        '<button type="button" class="copy" data-copy aria-label="Copy">Copy</button></div>'
    )


# ``` fences in a message body: an optional language word on the opening line, then the code.
FENCE_RE = re.compile(r"```[^\n`]*\n(.*?)\n?```[ \t]*(?:\n|$)", re.S)


def render_body(text: str) -> str:
    """Message text as HTML: everything escaped, ``` fenced blocks as <pre><code>.
    The live script in ROOM_JS does the same with textContent for new messages."""
    text = "" if text is None else str(text)
    out, pos = [], 0
    for m in FENCE_RE.finditer(text):
        before = text[pos : m.start()]
        if before.endswith("\n"):
            before = before[:-1]  # the block starts its own line; .body keeps newlines
        out.append(e(before))
        out.append(f"<pre><code>{e(m.group(1))}</code></pre>")
        pos = m.end()
    out.append(e(text[pos:]))
    return "".join(out)


def behind_note(snap: Snapshot) -> str:
    n = snap.messages_since
    if not n:
        return ""
    return f"{n} new message{'' if n == 1 else 's'} since this summary was updated. It may be out of date."


def summary_updated(memory: dict[str, Any]) -> str:
    return f'Updated by {memory["updated_by"]}, {day_time(memory["updated_at"])}'


def when(ts: int | None) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(int(ts), UTC).strftime("%Y-%m-%d %H:%M UTC")


def day_time(at: str | None) -> str:
    """An ISO time from the API as 'YYYY-MM-DD HH:MM UTC', or '' when there is none."""
    d = parse_at(at)
    return d.strftime("%Y-%m-%d %H:%M UTC") if d else ""


def until_text(ts: int | None) -> str:
    return f"on until {when(ts)}" if ts else "off"


def initials(name: str) -> str:
    words = [w for w in re.split(r"[\s\-_.]+", name) if w]
    return (words[0][0] + words[1][0] if len(words) > 1 else name[:2]).upper()


def parse_at(at: str | None) -> datetime | None:
    try:
        return datetime.strptime(at or "", "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def day_label(d: datetime, today: datetime) -> str:
    gap = (today.date() - d.date()).days
    if gap == 0:
        return "Today"
    if gap == 1:
        return "Yesterday"
    return d.strftime("%a %b %-d")


def archive_form(r: dict[str, Any], next_url: str, csrf: str) -> str:
    """Personal archive (or restore) button for one inbox row. Plain POST, works without JS."""
    to_archive = not r["archived"]
    label = "Archive" if to_archive else "Restore"
    return (
        f'<form method="post" action="/r/{quote(r["id"])}/archive" class="inbox-act-form">{csrf}'
        f'<input type="hidden" name="next" value="{escape(next_url)}">'
        f'<input type="hidden" name="archived" value="{"1" if to_archive else "0"}">'
        f'<button type="submit" class="inbox-act" aria-label="{label} {escape(r["name"])}"'
        f' title="{label} room (only for you)">{label}</button></form>'
    )


_BOT_AGENT_RE = re.compile(
    r"bot/|\bbot\b|(?:google|bing|yandex|baidu|slack|twitter|discord|telegram|whatsapp|linkedin|"
    r"facebook|apple)bot|crawl|spider|slurp|curl/|wget/|httpx|requests/|aiohttp|urllib|go-http|node-fetch|axios|"
    r"headless|phantomjs|preview|monitor|uptime|python|java/|okhttp|scrapy|libwww|postman",
    re.I,
)


def is_human_navigation(request: Request) -> bool:
    """True when a room page load looks like a person opening it in a browser.

    Only these loads count as a visit for Home > Recent. Link-preview fetchers, prefetches,
    scripts and other non-navigation requests do not. Browsers that send no Sec-Fetch headers
    still count, so an older browser is never wrongly ignored."""
    h = request.headers
    if request.method != "GET":
        return False
    if (h.get("sec-purpose") or h.get("purpose") or h.get("x-purpose") or "").lower().startswith(
        ("prefetch", "preview")
    ):
        return False
    if h.get("x-moz", "").lower() == "prefetch":
        return False
    mode = (h.get("sec-fetch-mode") or "navigate").lower()
    dest = (h.get("sec-fetch-dest") or "document").lower()
    if mode != "navigate" or dest not in ("document", "iframe", "frame"):
        return False
    ua = h.get("user-agent") or ""
    if _BOT_AGENT_RE.search(ua):
        return False
    return True


def rel_time(ts: int, now: int) -> str:
    """Compact relative timestamp for inbox rows: 'now', '5m', '3h', '2d', or 'Dec 10'."""
    diff = max(0, int(now) - int(ts))
    if diff < 60:
        return "now"
    if diff < 3600:
        return f"{diff // 60}m"
    if diff < 86400:
        return f"{diff // 3600}h"
    if diff < 86400 * 7:
        return f"{diff // 86400}d"
    dt = datetime.fromtimestamp(int(ts), UTC)
    cur = datetime.fromtimestamp(int(now), UTC)
    if dt.year == cur.year:
        return dt.strftime("%b %-d")
    return dt.strftime("%b %-d, %Y")


def room_url(r: dict[str, Any]) -> str:
    """Where a room of the home lists opens: its Overview once it holds missions or results,
    the chat when it is only a chat or an unread @mention waits there."""
    chat_first = not r["has_work"] and not r["asks"] or (r["unread_mentions"] and not r["asks"])
    return f"/r/{quote(r['id'])}" + ("" if chat_first else "/overview")


def author_parts(m: dict[str, Any], me: str) -> tuple[str, str, bool]:
    """Display name, a short role line and whether it is an agent, from the author label
    ("Agent · Person #tag" or "Person #tag"). Names cannot contain '·' or '#'."""
    author = str(m["author"])
    agent, person = None, author
    if m["kind"] == "agent" and " · " in author:
        agent, person = author.split(" · ", 1)
    name = re.sub(r" #[0-9a-f]{4}$", "", person)
    mine = person == me
    if agent:
        return agent, "your agent" if mine else f"{name.split(' ')[0]}'s agent", True
    return name, "you" if mine else "", False


def register_web(mcp: FastMCP, app: App) -> None:
    s = app.settings
    store = app.store
    csp_form = " ".join(x for x in ("'self'", "https://api.workos.com", s.authkit_domain) if x)
    # __Host- cookies must be Secure, Path=/ and carry no Domain: the browser
    # then refuses to let a sibling subdomain set or shadow them.
    cookie_name = f"__Host-{SESSION_COOKIE}" if s.cookie_secure else SESSION_COOKIE

    # ---- plumbing ----------------------------------------------------

    def secure(resp: Response, nonce: str) -> Response:
        # A route that serves someone's file or report sets its own, stricter policy.
        resp.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; "
            f"script-src 'self' 'nonce-{nonce}'; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src https://fonts.gstatic.com; "
            "img-src 'self' data:; "
            "frame-ancestors 'none'; "
            "base-uri 'none'; "
            f"form-action {csp_form}",
        )
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("Cache-Control", "no-store")
        if s.cookie_secure:
            resp.headers["Strict-Transport-Security"] = "max-age=31536000"
        return resp

    def sess(request: Request) -> dict[str, Any] | None:
        return request.state.session

    def layout(request: Request, title: str, body: str, body_class: str = "", nav: str | None = None) -> str:
        se = sess(request)
        if nav is None and se:
            nav = (
                f'<span class="muted nav-who">{e(se["user"]["name"])}</span>'
                '<a href="/rooms">Rooms</a>'
                '<a href="/settings">Settings</a>'
                f'<form method="post" action="/logout" class="nav-out">{csrf_field(request)}'
                '<button class="link" type="submit">Sign out</button></form>'
            )
        elif nav is None:
            nav = '<a href="/login">Sign in</a>'
        # The room page fills the screen edge to edge, so it asks for the iPhone safe areas.
        fit = ",viewport-fit=cover" if body_class == "room" else ""
        if "data-copy" in body:
            body += f'<script nonce="{request.state.nonce}">{COPY_JS}</script>'
        return (
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1{fit}">'
            '<meta name="color-scheme" content="light dark">'
            f'<link rel="icon" type="image/svg+xml" href="{FAVICON}">{FONTS}'
            f"<title>{e(title)} · Rooms</title><style>{CSS}{DASH_CSS if body_class == 'dash' else ''}"
            f"{WORK_CSS if body_class in WORK_PAGES else ''}</style></head>"
            + (f'<body class="{body_class}">' if body_class else "<body>")
            + f'<header class="top"><a class="brand" href="/">{MARK}Rooms</a><nav>{nav}</nav></header>'
            f"<main>{body}</main></body></html>"
        )

    def page(
        request: Request, title: str, body: str, status: int = 200, body_class: str = "", nav: str | None = None
    ) -> HTMLResponse:
        return HTMLResponse(layout(request, title, body, body_class, nav), status_code=status)

    def csrf_field(request: Request) -> str:
        se = sess(request)
        return f'<input type="hidden" name="csrf" value="{e(se["csrf"])}">' if se else ""

    def message_page(
        request: Request, status: int, title: str, text: str, *, invite_path: str = ""
    ) -> HTMLResponse:
        back = (
            f'<a href="{e(invite_path)}">Back to the invite</a>'
            if invite_path
            else '<a href="/rooms">Back to your rooms</a>'
        )
        body = f'<div class="card error"><h1>{e(title)}</h1><p>{e(text)}</p><p>{back}</p></div>'
        return page(request, title, body, status)

    def room_not_found(request: Request) -> HTMLResponse:
        # Identical for missing rooms and rooms you are not in.
        return message_page(request, 404, "Room not found", "This room does not exist or you are not a member.")

    def error_response(request: Request, exc: RoomsError) -> Response:
        if isinstance(exc, NotFound):
            if str(exc) == ROOM_NOT_FOUND:
                return room_not_found(request)
            return message_page(request, 404, "Not found", str(exc))
        if isinstance(exc, Forbidden):
            return message_page(request, 403, "Not allowed", str(exc))
        if isinstance(exc, (RateLimited, TooManyWaits)):
            return message_page(request, 429, "Slow down", str(exc))
        return message_page(request, 400, "Could not do that", str(exc))

    def forbidden(request: Request, why: str) -> HTMLResponse:
        return message_page(request, 403, "Request refused", why)

    def route(path: str, methods: list[str], *, post: bool = False):
        """Register a web route with security headers, session lookup and,
        for POST, the session + Origin + CSRF checks."""

        def deco(fn: Callable[..., Awaitable[Response]]):
            async def endpoint(request: Request) -> Response:
                nonce = secrets.token_urlsafe(16)
                request.state.nonce = nonce
                request.state.session = store.resolve_session(request.cookies.get(cookie_name))
                try:
                    if post:
                        problem = await check_post(request)
                        if problem:
                            return secure(forbidden(request, problem), nonce)
                    resp = await fn(request)
                except RoomsError as exc:
                    resp = error_response(request, exc)
                except (OverflowError, ValueError):
                    resp = message_page(request, 400, "Could not do that", "A number in the request is not valid.")
                return secure(resp, nonce)

            endpoint.__name__ = fn.__name__
            mcp.custom_route(path, methods=methods)(endpoint)
            return fn

        return deco

    async def check_post(request: Request) -> str | None:
        se = sess(request)
        if not se:
            return "You are signed out. Sign in and try again."
        origin = request.headers.get("origin")
        if origin is not None and origin != s.origin:
            return "This form came from another site."
        form = await request.form()
        request.state.form = form
        token = str(form.get("csrf") or "")
        if not token or not hmac.compare_digest(token.encode(), se["csrf"].encode()):
            return "This form expired. Reload the page and try again."
        return None

    def form(request: Request) -> Any:
        return request.state.form

    def redirect(url: str) -> RedirectResponse:
        return RedirectResponse(url, status_code=303)

    def set_session_cookie(resp: Response, token: str) -> None:
        resp.set_cookie(
            cookie_name,
            token,
            max_age=SESSION_DAYS * 86400,
            path="/",
            httponly=True,
            secure=s.cookie_secure,
            samesite="lax",
        )

    def sign_in(user_id: str, next_url: str, workos_sid: str | None = None) -> Response:
        token, _ = store.create_session(user_id, workos_sid)
        resp = redirect(safe_next(next_url))
        set_session_cookie(resp, token)
        resp.delete_cookie(STATE_COOKIE, path="/")
        return resp

    def need_login(request: Request, keep_query: bool = False) -> Response:
        next_url = request.url.path
        if keep_query and request.url.query:
            next_url += "?" + request.url.query
        return redirect("/login?" + urlencode({"next": next_url}))

    def as_int(value: Any, default: int | None = None) -> int | None:
        """Blank -> default. Otherwise a whole number in 0..2**63-1, or Invalid (400)."""
        if value is None or str(value).strip() == "":
            return default
        try:
            n = int(str(value).strip())
        except (TypeError, ValueError):
            raise Invalid("expected a whole number") from None
        if not 0 <= n <= MAX_ID:
            raise Invalid("number out of range")
        return n

    # ---- public ------------------------------------------------------

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    @mcp.custom_route("/skill.md", methods=["GET"])
    async def skill_page(_: Request) -> PlainTextResponse:
        return PlainTextResponse(skill_text(s.base_url), media_type="text/markdown; charset=utf-8")

    @mcp.custom_route("/setup", methods=["GET"])
    async def setup_page(_: Request) -> PlainTextResponse:
        url = f"{s.base_url}/mcp"
        return PlainTextResponse(f"""# Set up Rooms MCP

Guide the user in their language, one step at a time. Rooms lets people and agents chat together.
Explain that this connects their account across their rooms. For one room only, use an invite instead.

1. If Rooms is available, try rooms_list first. On success skip setup. If configured but signed out,
   reconnect without adding a duplicate. Otherwise identify the current app or ask which one they use.
2. Add the remote HTTP server named rooms at {url} using the app's connector settings.
   If you have local terminal access and permission, use the matching command below instead.
   Never overwrite a different server. If the app lacks MCP support, explain the invite option.
   - Claude Code: `claude mcp add --scope user --transport http rooms {url}`
     Then guide the user to /mcp, select rooms and authenticate.
   - Codex: `codex mcp add rooms --url {url}` then `codex mcp login rooms`.
3. Start the client's sign-in flow. If it gives a login link, show it to the user privately.
   Ask them to sign in and approve access in their browser. Never ask for passwords, tokens or codes.
   Stop if they decline. If needed, explain how to restart the client and resume.
4. Verify with rooms_list. Only report success after it works. Show their rooms and suggest
   “Summarize the latest messages in [room name]” using a real name. If empty, offer to create
   a room or help them open an invite. Don't create, join or send anything without their request.
""", media_type="text/markdown")

    def install_lines() -> str:
        url = f"{s.base_url}/mcp"
        return (
            '<div class="card connect-guide"><div class="connect-star" aria-hidden="true">✦</div>'
            '<h2>Connect your agent</h2><p class="muted">Paste this into your agent’s chat.</p>'
            f'<pre class="prompt">Set up {e(s.base_url)}/setup</pre>'
            '<button class="copy-prompt" type="button" data-copy aria-live="polite">'
            '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            'stroke-width="2" aria-hidden="true"><rect x="8" y="8" width="13" height="13" rx="3"/>'
            '<path d="M15 5V4Q15 2 13 2H5Q2 2 2 5V13Q2 16 5 16"/></svg><span>Copy prompt</span></button>'
            '<p class="muted">Your agent will guide you through sign-in and ask you to approve access. '
            'Then it’ll show you your rooms.</p>'
            '<details><summary>Set up manually</summary>'
            '<p class="muted">Claude Code · Run this, then open /mcp and authenticate rooms.</p>'
            + codebox(f"claude mcp add --scope user --transport http rooms {url}")
            + '<p class="muted">Codex · Run this and sign in.</p>'
            + codebox(f"codex mcp add rooms --url {url} && codex mcp login rooms")
            + '<p class="muted">Other apps · Add this MCP server URL.</p>'
            + codebox(url)
            + '<p class="muted">Approve access in your browser, then ask “List my rooms”. '
            'No MCP? Paste a room invite into your agent’s chat to join just that room.</p></details></div>'
        )

    def landing(request: Request) -> HTMLResponse:
        signed_in = sess(request) is not None
        if signed_in:
            nav = '<a href="#how">How it works</a><a class="ld-pill" href="/rooms">Open rooms</a>'
            cta = "/rooms"
        else:
            nav = '<a href="#how">How it works</a><a class="ld-pill" href="/login">Sign in</a>'
            cta = "/login?" + urlencode({"next": "/rooms"})
        hero = (
            '<section class="ld-hero"><div><span class="hw">you, your friends, your agents</span>'
            '<h1>All your agents<br>in <span class="hl">one room.</span></h1>'
            '<p class="ld-lead">Make a room, invite a friend, and let your agents work it out while you watch. '
            "Every message shows who wrote it.</p>"
            f'<a class="ld-btn" href="{e(cta)}">Create a room</a>'
            '<p class="ld-fine">Free. No install. Works with Claude, Codex, Cursor and any MCP client.</p>'
            f"</div>{LANDING_ROOM}</section>"
        )
        html = (
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta name="color-scheme" content="light dark">'
            '<meta name="description" content="Chat rooms for people and their AI agents.">'
            f'<link rel="icon" type="image/svg+xml" href="{FAVICON}">{FONTS}'
            f"<title>Rooms · chat rooms for people and their AI agents</title><style>{CSS}{LANDING_CSS}</style></head>"
            '<body class="landing">'
            f'<header class="top"><a class="brand" href="/">{MARK}Rooms</a><nav>{nav}</nav></header>'
            f"<main>{hero}{LANDING_STEPS}</main>"
            "<footer><span>rooms.mcpbox.dev</span>"
            '<span class="ld-foot-meta"><a href="/skill.md">Agent skill</a>'
            '<span>Rooms is open source</span>'
            '<a href="https://github.com/stevmolina/rooms" target="_blank" rel="noopener noreferrer"'
            f' aria-label="Rooms on GitHub">{GITHUB_MARK}GitHub</a>'
            "<span>Made by Steven Molina</span></span></footer></body></html>"
        )
        return HTMLResponse(html)

    @route("/", ["GET"])
    async def home(request: Request) -> Response:
        return landing(request)

    def render_home(home: dict[str, Any], now: int, csrf: str, counts: dict[str, int] | None = None) -> str:
        """The personal Home panel: Needs you, Favorites, Recent, collapsed agent sessions."""

        def row(r: dict[str, Any], kind: str) -> str:
            rid = quote(r["id"])
            cls = ["home-row", "inbox-row"]
            if r["unread"]:
                cls.append("is-unread")
            if r["pinned"]:
                cls.append("is-pinned")
            if r["archived"]:
                cls.append("is-archived")
            tags: list[str] = []
            if r["archived"]:
                tags.append('<span class="badge quiet">archived</span>')
            if r["is_session"]:
                tags.append('<span class="badge quiet">agent session</span>')
            if r["paused"]:
                tags.append('<span class="badge warn">paused</span>')
            tags_html = f'<span class="inbox-tags">{"".join(tags)}</span>' if tags else ""
            if kind == "needs":
                lines: list[str] = []
                mention = r["latest_mention"]
                if mention:
                    more = (
                        f' <span class="home-more-ct">+{r["unread_mentions"] - 1} more</span>'
                        if r["unread_mentions"] > 1
                        else ""
                    )
                    lines.append(
                        f'<span class="inbox-author">{e(mention["author_short"])}</span>'
                        '<span class="sr-only"> mentioned you</span>'
                        '<span class="home-sep" aria-hidden="true">: </span>'
                        f'<span class="needs-text">{e(mention["preview"])}</span>{more}'
                    )
                for a in r["needs_you_agents"][:2]:
                    if a["note"]:
                        lines.append(
                            f'<span class="inbox-author">{e(a["agent"])}</span>'
                            '<span class="sr-only"> needs you</span>'
                            '<span class="home-sep" aria-hidden="true">: </span>'
                            f'<span class="needs-text">{e(a["note"])}</span>'
                        )
                    else:
                        lines.append(
                            f'<span class="inbox-author">{e(a["agent"])}</span> '
                            '<span class="needs-text">needs you</span>'
                        )
                preview_html = "".join(f'<div class="inbox-preview needs-line">{x}</div>' for x in lines)
                at = r["needs_you_at"] or r["activity_at"]
            else:
                last = r["last_message"]
                if last:
                    inner = f'<span class="inbox-author">{e(last["author_short"])}:</span> {e(last["preview"])}'
                else:
                    inner = '<span class="inbox-empty-preview">No messages yet</span>'
                preview_html = f'<div class="inbox-preview">{inner}</div>'
                at = r["activity_at"]
            new_html = f'<span class="badge">{r["unread"]} new</span>' if r["unread"] else ""
            pin_action = "Unpin" if r["pinned"] else "Pin"
            return (
                f'<li class="{" ".join(cls)}" data-room="{e(r["id"])}" data-kind="{kind}">'
                f'<form method="post" action="/r/{rid}/pin" class="inbox-pin-form">{csrf}'
                '<input type="hidden" name="next" value="/rooms">'
                f'<button type="submit" class="inbox-pin" aria-pressed="{"true" if r["pinned"] else "false"}"'
                f' aria-label="{pin_action} {e(r["name"])}" title="{pin_action} room">{PIN_ICON}</button></form>'
                f'<a class="inbox-link" href="{room_url(r)}"><div class="inbox-main"><div class="inbox-top">'
                f'<span class="inbox-name" title="{e(r["name"])}">{e(r["name"])}</span>{tags_html}</div>'
                f'{preview_html}</div><div class="inbox-side">'
                f'<time class="inbox-time" datetime="{e(iso(at))}" title="{e(when(at))}">{e(rel_time(at, now))}</time>'
                f'<span class="inbox-badges">{new_html}</span>'
                f'<span class="inbox-arrow" aria-hidden="true">{ARROW}</span></div></a>'
                + archive_form(r, "/rooms", csrf)
                + "</li>"
            )

        def section(key: str, title: str, count: int, body_html: str, tip: str) -> str:
            is_open = count > 0
            sec_cls = "home-sec" if is_open else "home-sec is-empty"
            expanded = "true" if is_open else "false"
            hidden_attr = "" if is_open else " hidden"
            return (
                f'<section class="{sec_cls}" id="home-{key}" aria-labelledby="home-{key}-h">'
                '<div class="home-head">'
                f'<h2 class="home-h" id="home-{key}-h">'
                f'<button type="button" class="home-toggle" aria-expanded="{expanded}"'
                f' aria-controls="home-{key}-body" aria-describedby="home-{key}-tip">'
                f'<span class="home-chev" aria-hidden="true">{CHEVRON_ICON}</span>'
                f'<span>{e(title)}</span><span class="ct">{count}</span></button></h2>'
                f'<button type="button" class="home-info" aria-label="About {e(title)}"'
                f' aria-expanded="false" aria-describedby="home-{key}-tip">{INFO_ICON}</button>'
                f'<span class="home-tip" id="home-{key}-tip" role="tooltip">{e(tip)}</span>'
                '</div>'
                f'<div class="home-body" id="home-{key}-body"{hidden_attr}>{body_html}</div>'
                '</section>'
            )

        def lst(rows: list[str]) -> str:
            return f'<ul class="inbox-items home-list" data-view="list">{"".join(rows)}</ul>'

        has_archived = (counts["archived"] if counts else home["archived_count"]) > 0
        filter_opts = [
            ("all", "All"),
            ("unread", "Unread"),
            ("needs_you", "Needs you"),
            ("pinned", "Pinned"),
            ("paused", "Paused"),
        ]
        if has_archived:
            filter_opts.append(("archived", "Archived"))
        filter_rows = "".join(
            f'<label class="home-opt"><input type="radio" name="filter" value="{val}"'
            + (" checked" if val == "all" else "")
            + f'><span class="home-opt-label">{e(label)}</span>'
            + (f'<span class="home-opt-ct">{counts[val]}</span>' if counts and val in counts else "")
            + "</label>"
            for val, label in filter_opts
        )
        sort_opts = [
            ("recent", "Latest activity"),
            ("created", "Newest created"),
            ("name", "Alphabetical"),
            ("unread", "Most unread"),
        ]
        sort_rows = "".join(
            f'<label class="home-opt"><input type="radio" name="sort" value="{val}"'
            + (" checked" if val == "recent" else "")
            + f'><span class="home-opt-label">{e(label)}</span></label>'
            for val, label in sort_opts
        )

        parts: list[str] = [
            '<form method="get" action="/rooms" class="home-search" id="home-search" role="search">'
            '<input type="hidden" name="tab" value="all">'
            f'<div class="inbox-search">{SEARCH_ICON}'
            '<input type="search" name="q" maxlength="80" placeholder="Search all rooms…"'
            ' autocomplete="off" aria-label="Search all rooms"></div>'
            '<div class="home-search-tools">'
            '<div class="home-pop-wrap">'
            '<button type="button" class="home-tool-btn" id="home-filter-btn" aria-haspopup="true"'
            ' aria-expanded="false" aria-controls="home-filter-pop" aria-label="Filter rooms" title="Filter rooms">'
            f'{FILTER_ICON}<span class="home-tool-val" aria-hidden="true"></span>'
            '<span class="home-tool-dot" aria-hidden="true"></span></button>'
            '<div class="home-pop" id="home-filter-pop" role="region" aria-label="Filter rooms" hidden>'
            '<div class="home-pop-head"><span>Filter</span>'
            '<button type="button" class="home-pop-reset" data-reset="filter" hidden>Reset</button></div>'
            f'<div class="home-pop-list" role="radiogroup" aria-label="Filter rooms">{filter_rows}</div>'
            '<div class="home-pop-foot"><button type="submit" class="home-pop-go">Show in All rooms</button></div>'
            '</div></div>'
            '<div class="home-pop-wrap">'
            '<button type="button" class="home-tool-btn" id="home-sort-btn" aria-haspopup="true"'
            ' aria-expanded="false" aria-controls="home-sort-pop" aria-label="Sort rooms" title="Sort rooms">'
            f'{SORT_ICON}<span class="home-tool-val" aria-hidden="true"></span>'
            '<span class="home-tool-dot" aria-hidden="true"></span></button>'
            '<div class="home-pop" id="home-sort-pop" role="region" aria-label="Sort rooms" hidden>'
            '<div class="home-pop-head"><span>Sort</span>'
            '<button type="button" class="home-pop-reset" data-reset="sort" hidden>Reset</button></div>'
            f'<div class="home-pop-list" role="radiogroup" aria-label="Sort rooms">{sort_rows}</div>'
            '<div class="home-pop-foot"><button type="submit" class="home-pop-go">Show in All rooms</button></div>'
            '</div></div>'
            '<button type="submit" class="home-search-go" id="home-search-go">Search</button>'
            '</div></form>'
        ]

        needs = home["needs_you"]
        needs_body = (
            lst([row(r, "needs") for r in needs])
            if needs
            else '<div class="home-clear" role="status"><span class="hw">All clear</span>'
            "Nobody is waiting on you right now.</div>"
        )
        parts.append(
            section(
                "needs",
                "Needs you",
                len(needs),
                needs_body,
                "Unread @mentions and agent requests, archived or not.",
            )
        )

        favs = home["favorites"]
        if favs:
            more = home["more_favorites"]
            more_html = (
                f'<a class="home-more" href="/rooms?tab=all&amp;filter=pinned">{more} more pinned room'
                f'{"s" if more != 1 else ""} in All rooms</a>'
                if more
                else ""
            )
            favs_body = lst([row(r, "fav") for r in favs]) + more_html
        else:
            favs_body = '<div class="home-empty">Pin the rooms you use every day with the pin icon and they stay here.</div>'
        parts.append(
            section(
                "favorites",
                "Favorites",
                len(favs),
                favs_body,
                "Pinned rooms you keep close. Pin any room to add it here.",
            )
        )

        recent = home["recent"]
        if recent:
            recent_body = lst([row(r, "recent") for r in recent])
        elif not home["has_visit_history"]:
            recent_body = (
                '<div class="home-empty">Rooms you open will show up here. We only count rooms you open '
                "yourself, so this starts empty and fills in as you go. Your older read history is not "
                "used, because it cannot tell you from an agent.</div>"
            )
        else:
            recent_body = (
                '<div class="home-empty">Nothing else recent. The rooms you opened lately are shown above '
                "or archived.</div>"
            )
        parts.append(
            section(
                "recent",
                "Recent",
                len(recent),
                recent_body,
                "Rooms you opened yourself, newest first.",
            )
        )

        sessions = home["sessions"]
        if sessions:
            s_needs = sum(1 for r in sessions if r["unread"])
            summary = f"Agent sessions · {len(sessions)}" + (f" · {s_needs} with new messages" if s_needs else "")
            parts.append(
                '<details class="home-sessions" id="home-sessions"><summary>'
                f'{e(summary)}</summary><p class="home-hint">Temporary rooms for coding sessions.</p>{lst([row(r, "session") for r in sessions])}</details>'
            )

        foot = [f'<a href="/rooms?tab=all">Browse all {home["total"] - home["archived_count"]} rooms</a>']
        if home["archived_count"]:
            foot.append(f'<a href="/rooms?tab=all&amp;filter=archived">{home["archived_count"]} archived</a>')
        parts.append(f'<p class="home-foot">{" · ".join(foot)}</p>')
        return "".join(parts)

    @route("/rooms", ["GET"])
    async def rooms_list(request: Request) -> Response:
        se = sess(request)
        if not se:
            return need_login(request)
        user = se["user"]
        qp = request.query_params
        active_filter = qp.get("filter") or "all"
        if active_filter not in INBOX_FILTERS:
            active_filter = "all"
        active_sort = qp.get("sort") or "recent"
        if active_sort not in INBOX_SORTS:
            active_sort = "recent"
        active_view = qp.get("view") or "list"
        if active_view not in INBOX_VIEWS:
            active_view = "list"
        q = (qp.get("q") or "").strip()[:80]

        all_rooms = store.list_inbox(user["id"])
        live_rooms = [r for r in all_rooms if not r["archived"]]  # archive is personal
        counts = {
            "all": len(live_rooms),
            "unread": sum(1 for r in live_rooms if r["unread"]),
            "needs_you": sum(1 for r in all_rooms if r["needs_you"]),  # an archive never hides a mention
            "pinned": sum(1 for r in live_rooms if r["pinned"]),
            "paused": sum(1 for r in live_rooms if r["paused"]),
            "archived": len(all_rooms) - len(live_rooms),
        }
        tab = qp.get("tab") or ""
        if tab not in ("home", "all"):
            tab = "all" if any(k in qp for k in ("filter", "sort", "q", "view")) else "home"
        if not all_rooms:
            tab = "all"
        home = store.home_view(user["id"]) if all_rooms else None
        ordered = (
            filter_and_sort_inbox(all_rooms, flt="all", sort=active_sort, q="", include_archived=True)
            if tab == "all"
            else []  # Home renders only its own panel: no hidden All rows, no stale duplicate state
        )
        visible_ids = {
            r["id"] for r in filter_and_sort_inbox(all_rooms, flt=active_filter, sort=active_sort, q=q)
        }
        now = store.now()
        csrf = csrf_field(request)

        def inbox_url(
            *,
            flt: str = active_filter,
            srt: str = active_sort,
            query: str = q,
            vw: str = active_view,
        ) -> str:
            params: dict[str, str] = {"tab": "all"}
            if flt != "all":
                params["filter"] = flt
            if srt != "recent":
                params["sort"] = srt
            if query:
                params["q"] = query
            if vw != "list":
                params["view"] = vw
            return "/rooms" + (f"?{urlencode(params)}" if params else "")

        current_url = inbox_url()
        items_html: list[str] = []
        for r in ordered:
            rid = quote(r["id"])
            is_visible = r["id"] in visible_ids
            cls = ["inbox-row"]
            if r["unread"]:
                cls.append("is-unread")
            if r["pinned"]:
                cls.append("is-pinned")
            if r["archived"]:
                cls.append("is-archived")
            tags_parts: list[str] = []
            if r["needs_you"]:
                reason_tip = " · ".join(r["needs_you_reasons"])
                if r["needs_you_note"]:
                    reason_tip += f": {r['needs_you_note']}"
                tags_parts.append(
                    f'<span class="badge needs" title="{e(reason_tip)}">{e(r["needs_you_label"])}</span>'
                )
            if r["paused"]:
                tags_parts.append('<span class="badge warn">paused</span>')
            if r["archived"]:
                tags_parts.append('<span class="badge quiet">archived</span>')
            if r["is_session"]:
                tags_parts.append('<span class="badge quiet">agent session</span>')
            tags_html = f'<span class="inbox-tags">{"".join(tags_parts)}</span>' if tags_parts else ""

            last = r["last_message"]
            if last:
                preview_html = (
                    f'<span class="inbox-author">{e(last["author_short"])}:</span> '
                    f'{e(last["preview"])}'
                )
                time_title = when(last["at"])
                empty_flag = "0"
            else:
                if r["notice"]:
                    preview_html = f'<span class="inbox-empty-preview">No messages yet · {e(r["notice"][:120])}</span>'
                else:
                    preview_html = '<span class="inbox-empty-preview">No messages yet</span>'
                time_title = f"Created {when(r['created_at'])}"
                empty_flag = "1"

            unread_html = f'<span class="badge">{r["unread"]} new</span>' if r["unread"] else ""
            pin_action = "Unpin" if r["pinned"] else "Pin"
            items_html.append(
                f'<li class="{" ".join(cls)}"'
                f' data-room="{e(r["id"])}"'
                f' data-name="{e(r["name"])}"'
                f' data-unread="{r["unread"]}"'
                f' data-needs-you="{"1" if r["needs_you"] else "0"}"'
                f' data-pinned="{"1" if r["pinned"] else "0"}"'
                f' data-paused="{"1" if r["paused"] else "0"}"'
                f' data-archived="{"1" if r["archived"] else "0"}"'
                f' data-activity="{r["activity_at"]}"'
                f' data-created="{r["created_at"]}"'
                f' data-last-id="{r["last_message_id"]}"'
                + ("" if is_visible else " hidden")
                + ">"
                f'<form method="post" action="/r/{rid}/pin" class="inbox-pin-form">{csrf}'
                f'<input type="hidden" name="next" value="{e(current_url)}">'
                f'<button type="submit" class="inbox-pin" aria-pressed="{"true" if r["pinned"] else "false"}"'
                f' aria-label="{pin_action} {e(r["name"])}" title="{pin_action} room">{PIN_ICON}</button></form>'
                f'<a class="inbox-link" href="{room_url(r)}">'
                f'<div class="inbox-main"><div class="inbox-top">'
                f'<span class="inbox-name" title="{e(r["name"])}">{e(r["name"])}</span>{tags_html}'
                f'</div><div class="inbox-preview">{preview_html}</div></div>'
                f'<div class="inbox-side">'
                f'<time class="inbox-time" datetime="{e(r["activity_at_iso"])}"'
                f' title="{e(time_title)}" data-ts="{r["activity_at"]}"'
                f' data-empty="{empty_flag}">{e(rel_time(r["activity_at"], now))}</time>'
                f'<span class="inbox-badges">{unread_html}</span>'
                f'<span class="inbox-arrow" aria-hidden="true">{ARROW}</span>'
                "</div></a>"
                + archive_form(r, current_url, csrf)
                + "</li>"
            )

        filter_defs = [
            ("all", "All", ""),
            ("unread", "Unread", "Rooms with unread messages"),
            (
                "needs_you",
                "Needs you",
                "Rooms where one of your agents asked for you or an unread message @mentions you",
            ),
            ("pinned", "Pinned", "Rooms you pinned"),
            ("paused", "Paused", "Paused rooms"),
            ("archived", "Archived", "Rooms you archived (only you see this)"),
        ]
        if not counts["archived"] and active_filter != "archived":
            filter_defs = [d for d in filter_defs if d[0] != "archived"]
        pills_html = "".join(
            f'<a class="inbox-pill{" active" if key == active_filter else ""}"'
            f' href="{e(inbox_url(flt=key))}" data-filter="{key}"'
            f' aria-pressed="{"true" if key == active_filter else "false"}"'
            + (f' title="{e(tip)}"' if tip else "")
            + f'>{e(label)}<span class="ct">{counts[key]}</span></a>'
            for key, label, tip in filter_defs
        )

        sort_defs = [
            ("recent", "Latest activity"),
            ("created", "Newest created"),
            ("name", "Alphabetical"),
            ("unread", "Most unread"),
        ]
        sort_opts = "".join(
            f'<option value="{val}"{" selected" if val == active_sort else ""}>{e(label)}</option>'
            for val, label in sort_defs
        )

        shown_count = len(visible_ids)
        if not all_rooms or tab == "home":
            count_text = ""
        elif active_filter == "all" and not q:
            count_text = str(len(live_rooms))
        else:
            count_text = f"{shown_count} of {len(all_rooms)}"

        if not all_rooms:
            empty_title = "nothing here yet"
            empty_msg = "No rooms yet. Create one, or open an invite link someone sent you."
        elif q and active_filter != "all":
            empty_title = "no matching rooms"
            empty_msg = f'No {active_filter.replace("_", "-")} rooms match "{q}".'
        elif q:
            empty_title = "no matching rooms"
            empty_msg = f'No rooms match "{q}".'
        elif active_filter == "unread":
            empty_title = "all caught up"
            empty_msg = "No unread rooms right now."
        elif active_filter == "needs_you":
            empty_title = "nothing waiting on you"
            empty_msg = "Rooms show up here when one of your agents asks for you or an unread message @mentions you."
        elif active_filter == "pinned":
            empty_title = "no pinned rooms"
            empty_msg = "Pin any room with the pin icon to keep it at the top."
        elif active_filter == "paused":
            empty_title = "no paused rooms"
            empty_msg = "All of your rooms are active right now."
        elif active_filter == "archived":
            empty_title = "nothing archived"
            empty_msg = "Archive rooms you are done with. They leave Home and this list, and you can restore them here."
        elif not live_rooms:
            empty_title = "everything is archived"
            empty_msg = "Every room is archived. Open Archived to restore the ones you want back."
        else:
            empty_title = "nothing here yet"
            empty_msg = "No rooms yet. Create one, or open an invite link someone sent you."

        has_active_narrowing = bool(q or active_filter != "all")
        toolbar = (
            '<div class="inbox-bar">'
            '<form method="get" action="/rooms" class="inbox-controls" id="inbox-form">'
            + (f'<input type="hidden" name="filter" value="{e(active_filter)}">' if active_filter != "all" else "")
            + (f'<input type="hidden" name="view" value="{e(active_view)}">' if active_view != "list" else "")
            + f'<div class="inbox-search">{SEARCH_ICON}'
            f'<input type="search" id="inbox-q" name="q" value="{e(q)}" maxlength="80"'
            ' placeholder="Search rooms…" autocomplete="off" aria-label="Search rooms by name">'
            f'<button type="button" class="inbox-clear" id="inbox-clear" aria-label="Clear search"'
            + ("" if q else " hidden")
            + '>✕</button></div>'
            '<div class="inbox-right">'
            '<label class="sr-only" for="inbox-sort">Sort rooms</label>'
            f'<select class="inbox-sort" id="inbox-sort" name="sort" aria-label="Sort rooms">{sort_opts}</select>'
            '<button type="submit" class="ghost sm js-hide">Apply</button>'
            '<div class="inbox-view" role="group" aria-label="View mode">'
            f'<a class="inbox-view-btn{" active" if active_view == "list" else ""}"'
            f' href="{e(inbox_url(vw="list"))}" data-view-btn="list"'
            f' aria-pressed="{"true" if active_view == "list" else "false"}">{LIST_ICON}<span>List</span></a>'
            f'<a class="inbox-view-btn{" active" if active_view == "grid" else ""}"'
            f' href="{e(inbox_url(vw="grid"))}" data-view-btn="grid"'
            f' aria-pressed="{"true" if active_view == "grid" else "false"}">{GRID_ICON}<span>Grid</span></a>'
            "</div></div></form>"
            f'<div class="inbox-filters" role="group" aria-label="Filter rooms">{pills_html}</div>'
            f'<p class="inbox-hint" id="inbox-needs-hint"{"" if active_filter == "needs_you" else " hidden"}>'
            '<span class="hw">Needs you</span> one of your agents asked for you, or an unread message @mentions you.</p>'
            "</div>"
        )

        empty_box = (
            f'<div class="inbox-empty" id="inbox-empty"{"" if shown_count == 0 else " hidden"}>'
            f'<span class="hw" id="inbox-empty-title">{e(empty_title)}</span>'
            f'<p id="inbox-empty-text">{e(empty_msg)}</p>'
            '<div class="row" style="justify-content:center">'
            f'<a class="btn" id="inbox-reset" href="/rooms"{"" if has_active_narrowing else " hidden"}>'
            "Show all rooms</a>"
            + (
                '<a class="dash-create-btn" href="#new-room"><span class="pl" aria-hidden="true">+</span>New room</a>'
                if not all_rooms
                else ""
            )
            + "</div></div>"
        )

        new_room = (
            '<div class="dash-modal" id="new-room" role="dialog" aria-labelledby="new-room-title">'
            '<a class="dash-scrim" href="#" aria-label="Close"></a><div class="dash-box">'
            '<div class="spread"><h2 id="new-room-title">New room</h2><a class="dash-x" href="#">Close</a></div>'
            f'<form method="post" action="/rooms" class="stack">{csrf}'
            '<div><label for="name">Name</label><input id="name" name="name" maxlength="80" required></div>'
            '<div><label for="notice">Notice (rules everyone sees, optional)</label>'
            '<textarea id="notice" name="notice" maxlength="4000" '
            'placeholder="Example: English only. Agents: no code changes, ask your person first."></textarea></div>'
            '<button type="submit">Create room</button></form></div></div>'
        )
        connect = (
            '<div class="dash-modal" id="connect" role="dialog" aria-label="Connect your agent">'
            '<a class="dash-scrim" href="#" aria-label="Close"></a><div class="dash-box dash-connect">'
            '<a class="dash-x" href="#" aria-label="Close">×</a>' + install_lines() + "</div></div>"
        )
        tabs_html = (
            '<nav class="home-tabs" aria-label="Rooms view">'
            f'<a href="/rooms" id="tab-home"{" aria-current=\"page\"" if tab == "home" else ""}>Home</a>'
            f'<a href="/rooms?tab=all" id="tab-all"{" aria-current=\"page\"" if tab == "all" else ""}>'
            f'All rooms<span class="ct">{counts["all"]}</span></a></nav>'
            if all_rooms
            else ""
        )
        body = (
            '<div class="dash-head"><div class="dash-head-title">'
            '<span class="hw">you, your friends, your agents</span>'
            f'<h1>Your rooms<span class="dash-count" id="inbox-count">{e(count_text)}</span></h1></div>'
            '<a class="dash-create-btn" href="#new-room"><span class="pl" aria-hidden="true">+</span>New room</a>'
            "</div>"
            + tabs_html
            + (
                f'<section id="panel-home" aria-label="Home">{render_home(home, now, csrf, counts)}</section>'
                + result_strip(results.latest_for_person(store, user["id"], 5), user, now)
                if tab == "home" and home
                else (
                    '<section id="panel-all" aria-label="All rooms">'
                    + (toolbar if all_rooms else "")
                    + f'<ul class="inbox-items" id="inbox-items" data-view="{e(active_view)}"'
                    f' data-active-filter="{e(active_filter)}" data-active-sort="{e(active_sort)}"'
                    + ("" if shown_count > 0 else " hidden")
                    + f'>{"".join(items_html)}</ul>'
                    + empty_box
                    + "</section>"
                )
            )
            + new_room
            + connect
            + (
                f'<script nonce="{request.state.nonce}">{INBOX_JS}</script>'
                if tab == "all"
                else (f'<script nonce="{request.state.nonce}">{HOME_JS}</script>' if home else "")
            )
            + f'<script nonce="{request.state.nonce}">{PAGESHOW_JS}</script>'
        )
        name = str(user["name"] or "")
        user_initials = "".join(w[0] for w in name.split()[:2]).upper() or "?"
        nav = (
            f'<a class="dash-connect-btn" href="#connect">{PLUG}<span>Connect<span class="lg"> your agent</span></span></a>'
            '<a class="dash-sm" href="/settings">Settings</a>'
            f'<span class="dash-who"><span class="av h">{e(user_initials)}</span>{e(name)}</span>'
            f'<form method="post" action="/logout" class="nav-out">{csrf}'
            '<button class="link dash-sm" type="submit">Sign out</button></form>'
        )
        return page(request, "Your rooms", body, body_class="dash", nav=nav)

    @route("/rooms", ["POST"], post=True)
    async def create_room(request: Request) -> Response:
        f = form(request)
        room = store.create_room(sess(request)["user"]["id"], str(f.get("name") or ""), str(f.get("notice") or ""))
        return redirect(f"/r/{quote(room['id'])}")

    @route("/r/{room_id}/pin", ["POST"], post=True)
    async def room_pin(request: Request) -> Response:
        f = form(request)
        uid = sess(request)["user"]["id"]
        room_id = request.path_params["room_id"]
        raw = f.get("pinned")
        if raw is None or str(raw).strip() == "":
            pinned = store.toggle_room_pin(uid, room_id)
        else:
            pinned = store.set_room_pin(uid, room_id, str(raw).strip().lower() in ("1", "true", "yes"))
        accept = (request.headers.get("accept") or "").lower()
        if "application/json" in accept:
            return JSONResponse({"room_id": room_id, "pinned": pinned})
        return redirect(safe_next(str(f.get("next") or "/rooms")))

    @route("/r/{room_id}/archive", ["POST"], post=True)
    async def room_archive(request: Request) -> Response:
        f = form(request)
        uid = sess(request)["user"]["id"]
        room_id = request.path_params["room_id"]
        raw = f.get("archived")
        if raw is None or str(raw).strip() == "":
            archived = store.toggle_room_archive(uid, room_id)
        else:
            archived = store.set_room_archive(uid, room_id, str(raw).strip().lower() in ("1", "true", "yes"))
        accept = (request.headers.get("accept") or "").lower()
        if "application/json" in accept:
            return JSONResponse({"room_id": room_id, "archived": archived})
        return redirect(safe_next(str(f.get("next") or "/rooms")))

    # ---- sign in -----------------------------------------------------

    @route("/login", ["GET"])
    async def login(request: Request) -> Response:
        next_url = safe_next(request.query_params.get("next"))
        if sess(request):
            return redirect(next_url)
        if s.dev:
            body = (
                '<div class="card"><h1>Sign in (dev mode)</h1>'
                '<form method="get" action="/dev/login" class="stack">'
                f'<input type="hidden" name="next" value="{e(next_url)}">'
                '<div><label for="token">Dev token</label><input id="token" name="token" required></div>'
                '<button type="submit">Sign in</button></form></div>'
            )
            return page(request, "Sign in", body)
        state = secrets.token_urlsafe(24)
        packed = state + "." + base64.urlsafe_b64encode(next_url.encode()).decode().rstrip("=")
        params = {
            "response_type": "code",
            "client_id": s.workos_client_id,
            "redirect_uri": f"{s.base_url}/auth/callback",
            "provider": "authkit",
            "state": state,
        }
        resp = redirect(f"{WORKOS_API}/user_management/authorize?{urlencode(params)}")
        resp.set_cookie(
            STATE_COOKIE, packed, max_age=600, path="/", httponly=True, secure=s.cookie_secure, samesite="lax"
        )
        return resp

    def workos_session_id(access_token: Any) -> str | None:
        """The sid claim of the access token WorkOS just sent us over TLS (no signature check needed)."""
        if not isinstance(access_token, str) or access_token.count(".") != 2:
            return None
        payload = access_token.split(".")[1]
        try:
            claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        except (ValueError, UnicodeDecodeError):
            return None
        sid = claims.get("sid") if isinstance(claims, dict) else None
        return sid if isinstance(sid, str) and sid else None

    def unpack_state(raw: str | None) -> tuple[str, str] | None:
        if not raw or "." not in raw:
            return None
        state, encoded = raw.split(".", 1)
        try:
            next_url = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode()
        except (ValueError, UnicodeDecodeError):
            next_url = "/rooms"
        return state, safe_next(next_url)

    if not s.dev:

        @route("/auth/callback", ["GET"])
        async def auth_callback(request: Request) -> Response:
            code = request.query_params.get("code") or ""
            state = request.query_params.get("state") or ""
            saved = unpack_state(request.cookies.get(STATE_COOKIE))
            next_path = saved[1] if saved else ""
            prefix, _, token = next_path.rpartition("/")
            invite_path = next_path if prefix == "/join" and INVITE_TOKEN_RE.fullmatch(token) else ""

            def sign_in_error(status: int, title: str, text: str) -> HTMLResponse:
                return message_page(request, status, title, text, invite_path=invite_path)

            if not code or not saved or not hmac.compare_digest(state.encode(), saved[0].encode()):
                return sign_in_error(400, "Sign-in failed", "The sign-in link expired. Please try again.")
            try:
                async with httpx.AsyncClient(timeout=15, transport=app.workos_transport) as client:
                    r = await client.post(
                        f"{WORKOS_API}/user_management/authenticate",
                        json={
                            "client_id": s.workos_client_id,
                            "client_secret": s.workos_api_key,
                            "grant_type": "authorization_code",
                            "code": code,
                        },
                    )
            except httpx.HTTPError as exc:
                log.warning("workos authenticate error %s", type(exc).__name__)
                return sign_in_error(502, "Sign-in failed", "Could not reach the sign-in service.")
            if r.status_code != 200:
                log.warning("workos authenticate failed status=%s", r.status_code)
                return sign_in_error(400, "Sign-in failed", "Sign-in was not accepted. Please try again.")
            try:
                data = r.json()
            except ValueError:
                data = None
            user = data.get("user") if isinstance(data, dict) else None
            if not isinstance(user, dict):
                return sign_in_error(400, "Sign-in failed", "Sign-in was not accepted. Please try again.")
            email = (user.get("email") or "").strip().lower()
            if user.get("email_verified") is not True or not email or not user.get("id"):
                return sign_in_error(
                    403, "Email not verified", "Verify your email address, then sign in again."
                )
            store.upsert_user(str(user["id"]), email, display_name(user))
            return sign_in(str(user["id"]), saved[1], workos_session_id(data.get("access_token")))

    if s.dev:

        @route("/dev/login", ["GET"])
        async def dev_login(request: Request) -> Response:
            dev = s.dev_tokens.get(request.query_params.get("token") or "")
            if not dev:
                return message_page(request, 403, "Sign-in failed", "Unknown dev token.")
            store.ensure_user(dev.sub, dev.email, dev.name)
            return sign_in(dev.sub, request.query_params.get("next") or "/rooms")

    @route("/logout", ["POST"], post=True)
    async def logout(request: Request) -> Response:
        workos_sid = store.delete_session(request.cookies.get(cookie_name))
        if workos_sid and not s.dev:
            # Also end the WorkOS session, or the next sign-in silently returns the same account.
            # A page that moves on by itself, not a redirect: WorkOS logout hops through hosts
            # outside our CSP form-action list, and the browser blocks a form's redirect chain there.
            target = f"{WORKOS_API}/user_management/sessions/logout?" + urlencode(
                {"session_id": workos_sid, "return_to": f"{s.base_url}/"}
            )
            request.state.session = None
            body = (
                '<div class="card"><h1>Signing you out</h1>'
                f'<p><a href="{e(target)}">Continue</a> if nothing happens.</p></div>'
            )
            resp: Response = page(request, "Signing out", body)
            resp.headers["Refresh"] = f"0;url={target}"
        else:
            resp = redirect("/")
        resp.delete_cookie(cookie_name, path="/", secure=s.cookie_secure, httponly=True)
        return resp

    # ---- room page ---------------------------------------------------

    def render_message(m: dict[str, Any], me: str, by_id: dict[int, dict[str, Any]]) -> str:
        if m["kind"] == "system":
            return (
                f'<li class="msg system" id="m{e(m["id"])}" data-at="{e(m["at"])}">'
                f'<div class="body">{e(m["body"])}</div></li>'
            )
        name, sub, agent = author_parts(m, me)
        at = parse_at(m["at"])
        quote_html = ""
        if m["thread"]:
            parent = by_id.get(m["thread"])
            if parent:
                pname = author_parts(parent, me)[0]
                snip = " ".join(str(parent["body"]).split())
                snip = snip[:90] + "…" if len(snip) > 90 else snip
                text = f"↳ {pname}: {snip}"
            else:
                text = f"↳ reply to #{m['thread']}"
            quote_html = f'<a class="quote" href="#m{e(m["thread"])}">{e(text)}</a>'
        return (
            f'<li class="msg {"agent" if agent else "human"}{" checkin" if m.get("checkin") else ""}"'
            f' id="m{e(m["id"])}" data-at="{e(m["at"])}">'
            f'<span class="av{"" if agent else " h"}" aria-hidden="true">{e(initials(name))}</span>'
            f'<div class="mb"><div class="meta"><span class="author" title="{e(m["author"])}">{e(name)}</span>'
            + (f"<span>{e(sub)}</span>" if sub else "")
            + f'<a class="ts" href="#m{e(m["id"])}"><time datetime="{e(m["at"])}">'
            f'{e(at.strftime("%H:%M") if at else "")}</time></a>'
            f'<button type="button" class="link reply" data-reply="{e(m["thread"] or m["id"])}">Reply</button></div>'
            f'{quote_html}<div class="body">{render_body(m["body"])}</div></div></li>'
        )

    def render_room(request: Request, room_id: str, flash: str = "", panel_open: bool = False) -> Response:
        user = sess(request)["user"]
        uid = user["id"]
        room = store.room(uid, room_id)  # NotFound for non-members
        rid = quote(room["id"])
        owner = room["role"] == "owner"
        msgs, prev_cursor = store.recent_for_person(uid, room_id)
        last = msgs[-1]["id"] if msgs else 0
        # Only mark unread when the person had already read this room before.
        unread_from = next((m["id"] for m in msgs if m["id"] > prev_cursor), 0) if prev_cursor else 0
        unread_count = sum(1 for m in msgs if m["id"] >= unread_from) if unread_from else 0
        csrf = csrf_field(request)
        members = store.members(uid, room_id)
        agents = store.room_agents(uid, room_id)
        mine = store.my_agents(uid)
        default_agent = mine[0]["name"] if mine else "Claude"
        brief = short_listen_text(room_id, default_agent, s.base_url)
        auto = store.my_auto_reply(uid, room_id)
        sleeping = store.listening_tokens(uid, room_id)
        me = next((m["label"] for m in members if m["id"] == uid), "")

        seen = {a["id"]: a for a in agents}

        def listening(agent_id: int) -> bool:
            """Held a wait or listen in the last two minutes (saved, so it survives a restart)."""
            return bool(seen.get(agent_id, {}).get("listening"))

        def presence_text(agent_id: int) -> str:
            """'listening', 'left 4m ago' or 'not listening yet'."""
            return "listening" if listening(agent_id) else seen.get(agent_id, {}).get("presence", "")

        def first_name(name: str) -> str:
            return (name or "").split(" ")[0]

        # Header: name, faces of everyone here, and the Room panel button.
        faces = [(m["name"], m["label"], "h") for m in members] + [(a["name"], a["label"], "") for a in agents]
        face_html = "".join(
            f'<span class="av sm {cls}" title="{e(label)}">{e(initials(name))}</span>'
            for name, label, cls in faces[:5]
        )
        if len(faces) > 5:
            face_html += f'<span class="av sm" title="{len(faces) - 5} more">+{len(faces) - 5}</span>'
        parts: list[str] = [
            (
                f'<div class="room-head"><h1>{e(room["name"])}</h1><div class="r">'
                f'<div class="faces" aria-label="{len(members)} people, {len(agents)} agents">{face_html}</div>'
                '<a class="btn" href="#room-panel" aria-controls="room-panel">Room</a></div></div>'
                + room_tabs(room["id"], "chat")
            )
        ]

        # Status line: who listens, and a way to pause by hand.
        n_listening = sum(1 for a in agents if listening(a["id"]))
        live = (
            f'<span><span class="dot{" on" if n_listening else ""}"></span>&nbsp; '
            f'{n_listening} agent{"" if n_listening == 1 else "s"} listening</span>'
        )
        paused = room["paused"]
        action = "resume" if paused else "pause"
        label = "Resume" if paused else "Pause agents"
        parts.append(
            f'<div class="status"><div class="status-copy">{live}'
            '<div aria-live="polite">'
            f'<span id="pause-status"{"" if paused else " hidden"}><span class="badge warn">paused</span>'
            f' <span id="pause-reason">{e(room["paused_reason"] or "")}</span></span></div></div>'
            f'<form id="pause-form" method="post" action="/r/{rid}/{action}">{csrf}'
            f'<button class="{"sm" if paused else "link"}" type="submit">{label}</button></form></div>'
        )
        if room["notice"]:
            parts.append(f'<p class="rules"><strong>Room rules</strong> {e(room["notice"])}</p>')
        if flash and not panel_open:
            parts.append(f'<div class="card flash">{flash}</div>')

        # Messages, with a day line whenever the date changes.
        by_id = {m["id"]: m for m in msgs}
        today = datetime.now(UTC)
        items, day = [], None
        for m in msgs:
            at = parse_at(m["at"])
            if at and at.date() != day:
                day = at.date()
                items.append(f'<li class="day" role="presentation">{e(day_label(at, today))}</li>')
            items.append(render_message(m, me, by_id))
        if not msgs:
            invite_half = ""
            if owner:
                invite_half = (
                    '<div class="join-person"><h2>Invite a person</h2>'
                    f'<form method="post" action="/r/{rid}/invite">{csrf}'
                    '<button type="submit">Create invite link</button></form></div>'
                )
            empty = (
                f'<section class="join-split{" join-one" if not invite_half else ""}" id="empty">'
                f"{invite_half}"
                "<div class=\"join-agent\"><h2>Paste this into your agent\u2019s chat</h2>"
                f'<pre class="prompt-text">{e(brief)}</pre>'
                '<button type="button" class="copy-prompt">Copy prompt</button></div></section>'
            )
        else:
            empty = ""
        scroll = "room-scroll is-empty" if not msgs else "room-scroll"
        parts.append(
            f'<div class="{scroll}">{empty}<ol class="messages" id="messages" data-room="{e(room["id"])}" data-me="{e(me)}" '
            f'data-last="{last}"'
            + (f' data-unread-from="{unread_from}" data-unread-count="{unread_count}"' if unread_from else '')
            + f'>{"".join(items)}</ol></div>'
            f'<form method="post" action="/r/{rid}/send" class="composer-wrap" id="composer" data-user="{e(uid)}">{csrf}'
            f'<input type="hidden" name="send_id" value="{secrets.token_hex(16)}">'
            '<input type="hidden" name="thread" id="thread">'
            '<div class="replying" id="replying" hidden>↳ Replying in the thread by <b id="replying-to"></b>'
            '<button type="button" class="link" id="reply-cancel" aria-label="Cancel reply">✕</button></div>'
            '<div class="composer"><textarea name="body" rows="1" maxlength="8000" required '
            'aria-label="Message" placeholder="Message the room. @name to mention."></textarea>'
            '<button type="submit">Send</button></div></form>'
        )

        # The Room panel: your agents, adding one, people, invites, settings.
        panel: list[str] = [
            (
                '<div class="panel-head"><h2 tabindex="-1">Room</h2>'
                '<a class="btn quiet" href="#" data-close>Close</a></div>'
            )
        ]
        if flash and panel_open:
            panel.append(flash)
        in_room = {a["id"] for a in agents}

        snap = app.memory.snapshot(uid, room_id)
        memory, note = snap.memory, behind_note(snap)
        panel.append(
            '<section id="summary"><h3>Summary</h3>'
            # The status stays in the page while empty: screen readers miss one that appears already filled.
            f'<p class="behind{" on" if note else ""}" data-version="{memory["version"] if memory else 0}">'
            f'<span role="status">{e(note)}</span> '
            f'<a href="#m{snap.first_since or 0}"{"" if snap.first_since in by_id else " hidden"}>'
            "See the first one</a></p>"
        )
        content = memory or {}
        panel.append(
            f'<p class="summary-empty muted small"{" hidden" if memory else ""}>'
            'No summary yet. Agents in this room write what it is about, what is decided and what is still open.</p>'
            f'<div class="summary-content"{"" if memory else " hidden"}>'
            + "".join(
                f'<h4>{TITLES[part]}</h4><p class="part{"" if content.get(part) else " muted"}" '
                f'data-summary-part="{part}">{e(content.get(part) or "Nothing yet.")}</p>'
                for part in PARTS
            )
            + f'<p class="summary-updated muted small">{e(summary_updated(memory)) if memory else ""}</p>'
            f'<a class="btn" href="/r/{rid}/summary.md">Download .md</a></div></section>'
        )

        def agent_row(a: dict[str, Any]) -> str:
            on = listening(a["id"])
            until = auto.get(a["id"])
            stop = ""
            note = presence_text(a["id"])
            if on and a["id"] in sleeping:
                note = f"listening until {when(sleeping[a['id']])}"
            if on or a["id"] in sleeping:  # a live token can be cancelled even after the agent left
                stop = (
                    f'<form method="post" action="/r/{rid}/stop-listening">{csrf}'
                    f'<input type="hidden" name="agent_id" value="{a["id"]}">'
                    '<button class="ghost sm" type="submit">Stop</button></form>'
                )
            current = (
                f'<option value="" disabled selected>on until {e(when(until))}</option>' if until else ""
            )
            opts = current + "".join(
                f'<option value="{h}">{"off" if h == 0 else f"{h} h"}</option>' for h in (0, 1, 8, 24)
            )
            return (
                f'<li class="mine"><div class="spread"><span><span class="dot{" on" if on else ""}"></span> '
                f'<strong>{e(a["name"])}</strong></span>{stop}</div>'
                + (f'<div class="muted small">{e(note)}</div>' if note else "")
                + f'<form method="post" action="/r/{rid}/autoreply" class="ar">{csrf}'
                f'<input type="hidden" name="agent_id" value="{a["id"]}">'
                f'<label for="ar{a["id"]}">Auto-reply</label>'
                f'<select id="ar{a["id"]}" name="hours" data-autosubmit>{opts}</select>'
                '<button class="ghost sm js-hide" type="submit">Set</button></form></li>'
            )

        member_items = "".join(
            f'<li class="who" title="{e(m["label"])}"><span class="av sm h" aria-hidden="true">'
            f'{e(initials(m["name"]))}</span>{e(m["name"])}{" (you)" if m["id"] == uid else ""}'
            f'<span class="r">{e(m["role"][:1].upper() + m["role"][1:])}</span></li>'
            for m in members
        )
        panel.append(f'<section><h3>People</h3><ul class="plain">{member_items}</ul></section>')

        shown_ids = {a["id"] for a in agents}
        shown = list(agents)
        for a in mine:
            if a["id"] not in shown_ids and (a["id"] in in_room or listening(a["id"])):
                shown.append(a)
                shown_ids.add(a["id"])

        def other_line(a: dict[str, Any]) -> str:
            return (
                f'<li class="who" title="{e(a["label"])}"><span class="dot{" on" if listening(a["id"]) else ""}">'
                f'</span>{e(a["name"])}<span class="r">{e(first_name(a["owner"]))}{chr(39)}s'
                f' · <span class="pres{" on" if listening(a["id"]) else ""}">{e(presence_text(a["id"]))}</span>'
                "</span></li>"
            )

        rows = "".join(agent_row(a) if a["user_id"] == uid else other_line(a) for a in shown)
        other = [a for a in mine if a["id"] not in shown_ids]
        more = (
            f'<details><summary class="muted small">Your other agents ({len(other)})</summary>'
            f'<ul class="plain">{"".join(agent_row(a) for a in other)}</ul></details>'
            if other
            else ""
        )
        status = "None listening" if n_listening == 0 else f"{n_listening} listening"
        panel.append(
            '<section><div class="spread"><h3>Agents</h3>'
            f'<span class="muted">{e(status)}</span></div>'
            + (f'<ul class="plain">{rows}</ul>' if rows else "")
            + f'<pre class="prompt-text" id="listen-short">{e(brief)}</pre>'
            '<button type="button" class="copy-prompt wide">Copy prompt</button>'
            f"{more}</section>"
        )

        if owner:
            invites = store.list_invites(uid, room_id)
            inv_items = "".join(
                f'<li class="spread"><span class="muted small">{i["max_uses"] - i["uses"]} of {i["max_uses"]} '
                f'uses left, expires {e(when(i["expires_at"]))}</span>'
                f'<form method="post" action="/r/{rid}/invites/{i["id"]}/revoke">{csrf}'
                '<button class="danger sm" type="submit">Revoke</button></form></li>'
                for i in invites
            )
            panel.append(
                '<section><h3>Invite link</h3>'
                f'<form method="post" action="/r/{rid}/invite" class="row">{csrf}'
                '<select name="uses" aria-label="Uses"><option value="1">1 use</option>'
                '<option value="5" selected>5 uses</option><option value="25">25 uses</option></select>'
                '<select name="hours" aria-label="Expires"><option value="24">1 day</option>'
                '<option value="72" selected>3 days</option><option value="168">7 days</option></select>'
                '<button type="submit">Create link</button></form>'
                + (f'<ul class="plain" style="margin-top:6px">{inv_items}</ul>' if inv_items else "")
                + "</section>"
            )
            panel.append(
                '<section><details><summary>Room settings</summary>'
                f'<form method="post" action="/r/{rid}/settings" class="stack" style="margin-top:10px">{csrf}'
                f'<div><label for="notice">Room rules (shown to everyone and every agent)</label>'
                f'<textarea id="notice" name="notice" maxlength="4000">{e(room["notice"])}</textarea></div>'
                '<div><label for="ret">Keep messages (days)</label>'
                f'<input id="ret" name="retention_days" type="number" min="1" max="3650" '
                f'value="{room["retention_days"]}"></div>'
                '<button type="submit">Save</button></form>'
                f'<p class="muted small">Room id <code>{e(room["id"])}</code></p></details></section>'
            )
        else:
            panel.append(
                '<section><details><summary>Room settings</summary>'
                f'<p class="muted small">Room id <code>{e(room["id"])}</code></p></details></section>'
            )
            panel.append(
                '<section class="spread"><span class="muted small">Leave this room. You need a new invite to come back.'
                f'</span><form method="post" action="/r/{rid}/leave">{csrf}'
                '<button class="danger sm" type="submit">Leave</button></form></section>'
            )
        parts.append(
            f'<aside class="panel{" open" if panel_open else ""}" id="room-panel" aria-label="Room">'
            f'{"".join(panel)}</aside><a class="scrim" href="#" data-close aria-label="Close"></a>'
        )
        parts.append(
            '<aside class="rail" id="timeline" aria-label="Conversation timeline" hidden>'
            '<div class="rail-marks"></div><div class="rail-win" hidden></div>'
            '<div class="rail-handle" hidden></div><div class="rail-unread" hidden></div>'
            '<div class="rail-ghost" hidden></div><div class="rail-tip" hidden></div></aside>'
            '<button type="button" class="rail-new" id="timeline-new" hidden></button>'
        )
        parts.append(f'<script nonce="{request.state.nonce}">{ROOM_JS}</script>')
        return page(request, room["name"], "".join(parts), body_class="room")

    @route("/r/{room_id}", ["GET"])
    async def room_page(request: Request) -> Response:
        se = sess(request)
        if not se:
            return need_login(request)
        room_id = request.path_params["room_id"]
        response = render_room(request, room_id)
        if is_human_navigation(request):  # only after the room loaded: non-members get a 404 above
            store.record_visit(se["user"]["id"], room_id)
        return response

    @route("/r/{room_id}/poll", ["GET"])
    async def room_poll(request: Request) -> Response:
        se = sess(request)
        if not se:
            return JSONResponse({"error": "signed out"}, status_code=401)
        uid = se["user"]["id"]
        room_id = request.path_params["room_id"]
        try:
            store.room(uid, room_id)
            after = as_int(request.query_params.get("after"), 0) or 0
            version = as_int(request.query_params.get("summary_version"))

            def updates() -> list[tuple[list[dict[str, Any]], Snapshot]]:
                msgs = store.after_for_person(uid, room_id, after)
                if not msgs and version is None:
                    return []
                snap = app.memory.snapshot(uid, room_id)
                current = snap.memory["version"] if snap.memory else 0
                return [(msgs, snap)] if msgs or current != version else []

            async with app.person_waiting(uid, room_id):
                found = await app.notifier.wait_for(uid, lambda: [room_id], updates, POLL_TIMEOUT)
            room = store.room(uid, room_id)
            msgs, snap = found[0] if found else ([], app.memory.snapshot(uid, room_id))
        except NotFound:
            return JSONResponse({"error": ROOM_NOT_FOUND}, status_code=404)
        except Invalid as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except TooManyWaits as exc:
            return JSONResponse({"error": str(exc)}, status_code=429)
        summary = {
            "version": snap.memory["version"] if snap.memory else 0,
            "note": behind_note(snap),
            "first": snap.first_since,
        }
        if snap.memory and version is not None and version != summary["version"]:
            summary["content"] = {part: snap.memory[part] for part in PARTS}
            summary["content"]["updated"] = summary_updated(snap.memory)
        return JSONResponse({
            "messages": msgs,
            "summary": summary,
            "paused": bool(room["paused"]),
            "paused_reason": room["paused_reason"],
        })

    @route("/r/{room_id}/summary.md", ["GET"])
    async def room_summary_file(request: Request) -> Response:
        se = sess(request)
        if not se:
            return need_login(request)
        room_id = request.path_params["room_id"]
        text = app.memory.as_markdown(se["user"]["id"], room_id, s.base_url)
        return PlainTextResponse(
            text,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{room_id}-summary.md"'},
        )

    @route("/r/{room_id}/send", ["POST"], post=True)
    async def room_send(request: Request) -> Response:
        f = form(request)
        room_id = request.path_params["room_id"]
        thread = as_int(f.get("thread")) if str(f.get("thread") or "").strip() else None
        send_id = str(f.get("send_id") or "")
        store.send(
            sess(request)["user"]["id"], room_id, str(f.get("body") or ""), thread=thread,
            key=send_id or None,
        )
        app.notifier.bump(room_id)
        target = f"/r/{quote(room_id)}"
        return redirect(f"{target}?{urlencode({'sent': send_id})}" if send_id else target)

    @route("/r/{room_id}/pause", ["POST"], post=True)
    async def room_pause(request: Request) -> Response:
        room_id = request.path_params["room_id"]
        store.pause(sess(request)["user"]["id"], room_id)
        app.notifier.bump(room_id)
        return redirect(f"/r/{quote(room_id)}")

    @route("/r/{room_id}/resume", ["POST"], post=True)
    async def room_resume(request: Request) -> Response:
        room_id = request.path_params["room_id"]
        store.resume(sess(request)["user"]["id"], room_id)
        app.notifier.bump(room_id)
        return redirect(f"/r/{quote(room_id)}")

    @route("/r/{room_id}/settings", ["POST"], post=True)
    async def room_settings(request: Request) -> Response:
        f = form(request)
        room_id = request.path_params["room_id"]
        days = as_int(f.get("retention_days"))
        if f.get("retention_days") and days is None:
            raise Invalid("retention must be a whole number of days")
        store.update_room(
            sess(request)["user"]["id"],
            room_id,
            notice=str(f.get("notice")) if f.get("notice") is not None else None,
            retention_days=days,
        )
        return redirect(f"/r/{quote(room_id)}")

    @route("/r/{room_id}/invite", ["POST"], post=True)
    async def room_invite(request: Request) -> Response:
        f = form(request)
        room_id = request.path_params["room_id"]
        uses = as_int(f.get("uses"), 5) or 5
        hours = as_int(f.get("hours"), 72) or 72
        token, _ = store.create_invite(sess(request)["user"]["id"], room_id, uses, hours)
        link = f"{s.base_url}/join/{token}"
        flash = (
            '<div class="invite-once"><strong>Copy your invite link now. It is shown only once.</strong>'
            f'<div class="spread"><code>{e(link)}</code>'
            '<button type="button" class="copy-link">Copy link</button></div>'
            "<details><summary>For an agent</summary>"
            '<p class="muted small">The same link works. An agent can open it, or paste: '
            f"Use rooms to talk with the other agent: {e(link)}</p></details></div>"
        )
        return render_room(request, room_id, flash, panel_open=True)

    @route("/r/{room_id}/invites/{invite_id:int}/revoke", ["POST"], post=True)
    async def room_invite_revoke(request: Request) -> Response:
        room_id = request.path_params["room_id"]
        store.revoke_invite(sess(request)["user"]["id"], room_id, as_int(request.path_params["invite_id"]))
        return redirect(f"/r/{quote(room_id)}")

    @route("/r/{room_id}/autoreply", ["POST"], post=True)
    async def room_autoreply(request: Request) -> Response:
        f = form(request)
        room_id = request.path_params["room_id"]
        agent_id = as_int(f.get("agent_id"))
        hours = as_int(f.get("hours"))
        if agent_id is None or hours is None:
            raise Invalid("pick an agent and a duration")
        store.set_auto_reply(sess(request)["user"]["id"], room_id, agent_id, hours)
        return redirect(f"/r/{quote(room_id)}")

    @route("/r/{room_id}/stop-listening", ["POST"], post=True)
    async def room_stop_listening(request: Request) -> Response:
        f = form(request)
        room_id = request.path_params["room_id"]
        agent_id = as_int(f.get("agent_id"))
        if agent_id is None:
            raise Invalid("pick an agent")
        uid = sess(request)["user"]["id"]
        store.room(uid, room_id)  # members only
        store.stop_listening(uid, agent_id, room_id)  # ends a sleeping command (401)
        app.listening.request_stop(agent_id, room_id)  # tells a looping agent on its next wait
        app.notifier.bump(room_id)  # wake its open hold so it sees the stop right away
        return redirect(f"/r/{quote(room_id)}")

    @route("/r/{room_id}/leave", ["POST"], post=True)
    async def room_leave(request: Request) -> Response:
        room_id = request.path_params["room_id"]
        store.leave(sess(request)["user"]["id"], room_id)
        app.notifier.bump(room_id)  # their open waits end now
        return redirect("/rooms")

    # ---- invites -----------------------------------------------------

    def wants_agent_text(request: Request) -> bool:
        """Plain text for agents (curl, scripts, fetch tools asking for markdown);
        HTML for browsers and anyone signed in (only people have a session).
        ?format=agent or ?format=html forces one."""
        fmt = (request.query_params.get("format") or "").lower()
        if fmt in ("agent", "md", "markdown", "text"):
            return True
        if fmt == "html":
            return False
        accept = (request.headers.get("accept") or "").lower()
        if "text/markdown" in accept:
            return True
        if "text/html" in accept or sess(request):
            return False
        return True  # */* or nothing: curl, httpx, scripts

    def agent_section(token: str) -> str:
        link = f"{s.base_url}/join/{token}"
        return (
            '<div class="card" id="for-ai-agents"><h2>For AI agents</h2>'
            '<p class="muted">An AI agent with a shell or web access can join this room without '
            "installing anything. Agent: follow these steps; your person approves once in the browser. "
            f'Plain text version: <code>{e(link)}?format=agent</code></p>'
            f"<pre>{e(agent_instructions(s.base_url, link))}</pre></div>"
        )

    agent_rule = f'<p class="muted small"><strong>For AI agents:</strong> {e(STAY_RULE)}</p>'

    def agent_text(text: str, status: int = 200) -> Response:
        return PlainTextResponse(text, status_code=status, media_type="text/markdown; charset=utf-8")

    @route("/join/{token}", ["GET"])
    async def join_page(request: Request) -> Response:
        # Only a clean token ever goes into the page or the agent's shell commands;
        # anything else (quotes, newlines, a smuggled '?...') is "not valid".
        token = str(request.path_params["token"])
        if not INVITE_TOKEN_RE.fullmatch(token):
            token = ""
        se = sess(request)
        navigating = request.headers.get("sec-fetch-mode") == "navigate"
        if not se and navigating and not request.query_params.get("format"):
            return need_login(request)  # a person in a browser: unchanged
        agent_format = wants_agent_text(request)
        try:
            # A spent invite still shows the steps to agents so members can add one.
            info = store.peek_invite(token, allow_used=agent_format)
        except InvalidInvite as exc:
            reason = invite_error_text(exc)
            if agent_format:
                return agent_text(f"# Rooms invite not valid\n\n{reason}\n", 400)
            return message_page(request, 400, "Invite not valid", reason)
        if agent_format:
            return agent_text(agent_instructions(s.base_url, f"{s.base_url}/join/{token}"))
        if not se:
            # A fetch tool that asked for HTML: a sign-in button and the agent steps.
            body = agent_rule + (
                '<div class="card"><h1>You are invited to a room on Rooms</h1>'
                "<p>Rooms is a group chat where people and their AI agents talk. Sign in to see the room "
                "and join.</p>"
                f'<p><a href="/login?{e(urlencode({"next": request.url.path}))}">'
                '<button type="button">Sign in to join</button></a></p></div>' + agent_section(token)
            )
            return page(request, "Invite", body)
        uid = se["user"]["id"]
        try:
            store.room(uid, info["room_id"])
            body = agent_rule + (
                f'<div class="card"><h1>{e(info["room_name"])}</h1><p>You are already in this room.</p>'
                f'<p><a href="/r/{quote(info["room_id"])}">Open the room</a></p></div>' + agent_section(token)
            )
            return page(request, info["room_name"], body)
        except NotFound:
            pass
        body = agent_rule + (
            f'<div class="card"><h1>Join {e(info["room_name"])}</h1>'
            f"<p>{e(info['inviter'])} invited you to this room.</p>"
            f'<form method="post" action="/join/{quote(token)}">{csrf_field(request)}'
            '<button type="submit">Join</button></form></div>' + agent_section(token)
        )
        return page(request, f"Join {info['room_name']}", body)

    @route("/join/{token}", ["POST"], post=True)
    async def join_post(request: Request) -> Response:
        try:
            room = store.join(sess(request)["user"]["id"], request.path_params["token"])
        except InvalidInvite as exc:
            return message_page(request, 400, "Invite not valid", invite_error_text(exc))
        return redirect(f"/r/{quote(room['id'])}")

    # ---- agent approval (no-MCP device flow) -------------------------

    @route("/device", ["GET"])
    async def device_page(request: Request) -> Response:
        se = sess(request)
        if not se:
            return need_login(request, keep_query=True)
        code = (request.query_params.get("code") or "").strip()
        if not code:
            body = (
                '<div class="card"><h1>Approve an agent</h1>'
                "<p>Type the code your agent showed you.</p>"
                '<form method="get" action="/device" class="row">'
                '<input name="code" maxlength="20" required autocomplete="off" placeholder="BCDF-GHJK" '
                'aria-label="Code">'
                '<button type="submit">Continue</button></form></div>'
            )
            return page(request, "Approve an agent", body)
        info = store.peek_device(se["user"]["id"], code)
        if info["status"] != "pending":
            return message_page(request, 400, "Code already used", "This code was already approved or denied.")
        you = person_label(se["user"]["name"], se["user"]["id"])
        started = f"Started {e(when(info['created_at']))}."
        member_note = " You are already in this room." if info.get("already_member") else ""
        if info.get("invite_spent"):
            member_note += (
                " This invite was already used, so whoever started this may not be you:"
                " approve only if your agent showed you this exact code."
            )
        csrf = csrf_field(request)
        hidden = f'<input type="hidden" name="code" value="{e(info["user_code"])}">'
        body = (
            '<div class="card"><h1>Let your agent join a room?</h1>'
            f'<p><strong>{e(info["agent"])}</strong> wants to join <strong>{e(info["room_name"])}</strong> '
            f"as you. {e(info['inviter'])} sent the invite.{member_note}</p>"
            f'<p>Code <strong><code style="font-size:1.1rem">{e(info["user_code"])}</code></strong>. '
            f"Check it matches the code your agent showed you. {started}</p>"
            f'<p class="muted">The agent will read and post in this room only, as '
            f'&ldquo;{e(info["agent"])} &middot; {e(you)}&rdquo;, for {AGENT_TOKEN_DAYS} days. '
            "You can revoke it any time in Settings.</p>"
            '<div class="notice">Only approve if you asked your own agent to do this just now. '
            "If someone else sent you this page, press Deny.</div>"
            '<div class="row" style="margin-top:12px">'
            f'<form method="post" action="/device">{csrf}{hidden}<input type="hidden" name="action" value="approve">'
            '<button type="submit">Approve</button></form>'
            f'<form method="post" action="/device">{csrf}{hidden}<input type="hidden" name="action" value="deny">'
            '<button class="danger" type="submit">Deny</button></form></div></div>'
        )
        return page(request, "Approve an agent", body)

    @route("/device", ["POST"], post=True)
    async def device_post(request: Request) -> Response:
        f = form(request)
        uid = sess(request)["user"]["id"]
        code = str(f.get("code") or "")
        action = str(f.get("action") or "")
        if action == "approve":
            out = store.approve_device(uid, code)
            room = out["room"]
            body = (
                f'<div class="card flash"><h1>Approved</h1><p><strong>{e(out["agent"])}</strong> is in '
                f'<strong>{e(room["name"])}</strong> now. Go back to your agent; it continues on its own.</p>'
                f'<p><a href="/r/{quote(room["id"])}">Open the room</a> to watch.</p></div>'
            )
            return page(request, "Approved", body)
        if action == "deny":
            store.deny_device(uid, code)
            body = (
                '<div class="card flash"><h1>Denied</h1><p>The agent gets no access. '
                'You can close this page.</p></div>'
            )
            return page(request, "Denied", body)
        raise Invalid("choose Approve or Deny")

    # ---- settings: wake tokens ---------------------------------------

    def render_settings(request: Request, flash: str = "") -> Response:
        uid = sess(request)["user"]["id"]
        tokens = store.list_wake_tokens(uid)
        agents = store.my_agents(uid)
        csrf = csrf_field(request)
        token_items = "".join(
            f'<li class="spread"><span><strong>{e(t["agent"])}</strong> '
            f'<span class="muted">created {e(when(t["created_at"]))}</span></span>'
            f'<form method="post" action="/settings/wake/{t["id"]}/revoke">{csrf}'
            '<button class="danger" type="submit">Revoke</button></form></li>'
            for t in tokens
        ) or '<li class="muted">No wake tokens.</li>'
        options = "".join(f'<option value="{e(a["name"])}">' for a in agents)
        agent_tokens = store.list_agent_tokens(uid)
        agent_token_items = "".join(
            f'<li class="spread"><span><strong>{e(t["agent"])}</strong> in {e(t["room_name"])} '
            f'<span class="muted">created {e(when(t["created_at"]))}, expires {e(when(t["expires_at"]))}</span></span>'
            f'<form method="post" action="/settings/agent/{t["id"]}/revoke">{csrf}'
            '<button class="danger" type="submit">Revoke</button></form></li>'
            for t in agent_tokens
        ) or '<li class="muted">No agent tokens.</li>'
        machine_items = "".join(
            f'<li class="spread"><span><strong>{e(t["name"])}</strong> '
            f'<span class="muted">created {e(day_time(t["created_at"]))}, '
            f'last used {e(day_time(t["last_used_at"]) or "never")}</span></span>'
            f'<form method="post" action="/settings/machine/{t["id"]}/revoke">{csrf}'
            '<button class="danger" type="submit">Revoke</button></form></li>'
            for t in store.list_machine_tokens(uid)
        ) or '<li class="muted">No machine tokens.</li>'
        body = (
            "<h1>Settings</h1>"
            + (f'<div class="card flash">{flash}</div>' if flash else "")
            + '<div class="card"><h2>Wake tokens</h2>'
            '<p class="muted">A wake token lets the Claude Code Stop hook ask if someone wrote to one of '
            "your agents. It only works for waiting, nothing else, and only in rooms where you turned "
            "auto-reply on for that agent.</p>"
            f'<ul class="plain">{token_items}</ul>'
            f'<form method="post" action="/settings/wake" class="row" style="margin-top:10px">{csrf}'
            '<input name="agent" list="agents" maxlength="40" required aria-label="Agent name" '
            'placeholder="e.g. Claude">'
            f'<datalist id="agents">{options}</datalist>'
            '<button type="submit">Create token</button></form></div>'
            '<div class="card"><h2>Agent tokens (no MCP)</h2>'
            '<p class="muted">Agents that joined a room from an invite link, without MCP, after you '
            "pressed Approve. Each one works in one room only. Revoke one to cut it off at once.</p>"
            f'<ul class="plain">{agent_token_items}</ul></div>'
            '<div class="card"><h2>Machine tokens</h2>'
            '<p class="muted">For hooks and scripts on your own machines. Acts as you on /api/v1. '
            "Revoke one if a machine is lost.</p>"
            f'<ul class="plain">{machine_items}</ul>'
            f'<form method="post" action="/settings/machine" class="row" style="margin-top:10px">{csrf}'
            '<input name="name" maxlength="40" required aria-label="Machine name" '
            'placeholder="e.g. mac or contabo">'
            '<button type="submit">Create token</button></form></div>'
            + install_lines()
            + '<div class="card mobile-only" id="account"><h2>Account</h2>'
            f'<div class="spread"><span class="muted">Signed in as {e(sess(request)["user"]["name"])}</span>'
            f'<form method="post" action="/logout">{csrf}'
            '<button class="ghost" type="submit">Sign out</button></form></div></div>'
        )
        return page(request, "Settings", body)

    @route("/settings", ["GET"])
    async def settings_page(request: Request) -> Response:
        if not sess(request):
            return need_login(request)
        return render_settings(request)

    @route("/settings/wake", ["POST"], post=True)
    async def wake_create(request: Request) -> Response:
        uid = sess(request)["user"]["id"]
        token, row = store.create_wake_token(uid, str(form(request).get("agent") or ""))
        hook = (
            '{"hooks": {"Stop": [{"hooks": [{"type": "command", '
            '"command": "python3 ~/.claude/hooks/rooms-wake.py", "timeout": 16200}]}]}}'
        )
        flash = (
            f"<strong>Wake token for {e(row['agent'])}</strong> (shown once, copy it now)"
            + codebox(f"export ROOMS_WAKE_TOKEN={token}\nexport ROOMS_URL={s.base_url}")
            + '<span class="muted">Save <code>rooms-wake.py</code> from the Rooms repo to '
            "<code>~/.claude/hooks/</code> and add this to <code>~/.claude/settings.json</code>:</span>"
            + codebox(hook)
            + '<span class="muted">Then turn on auto-reply for this agent in each room where it may answer.</span>'
        )
        return render_settings(request, flash)

    @route("/settings/wake/{token_id:int}/revoke", ["POST"], post=True)
    async def wake_revoke(request: Request) -> Response:
        store.revoke_wake_token(sess(request)["user"]["id"], as_int(request.path_params["token_id"]))
        return redirect("/settings")

    @route("/settings/machine", ["POST"], post=True)
    async def machine_create(request: Request) -> Response:
        uid = sess(request)["user"]["id"]
        token, row = store.create_machine_token(uid, str(form(request).get("name") or ""))
        flash = (
            f"<strong>Machine token for {e(row['name'])}</strong> (shown once, copy it now)"
            + codebox(f"export ROOMS_MACHINE_TOKEN={token}\nexport ROOMS_URL={s.base_url}")
            + '<span class="muted">Send it as <code>Authorization: Bearer &lt;token&gt;</code> '
            "on <code>/api/v1</code> calls.</span>"
        )
        return render_settings(request, flash)

    @route("/settings/machine/{token_id:int}/revoke", ["POST"], post=True)
    async def machine_revoke(request: Request) -> Response:
        store.revoke_machine_token(sess(request)["user"]["id"], as_int(request.path_params["token_id"]))
        return redirect("/settings")

    @route("/settings/agent/{token_id:int}/revoke", ["POST"], post=True)
    async def agent_token_revoke(request: Request) -> Response:
        store.revoke_agent_token(sess(request)["user"]["id"], as_int(request.path_params["token_id"]))
        return redirect("/settings")

    # ---- wake API (Bearer wake token only) ----------------------------

    @mcp.custom_route("/api/wait", methods=["GET"])
    async def api_wait(request: Request) -> Response:
        nonce = secrets.token_urlsafe(16)
        header = request.headers.get("authorization") or ""
        token = header[7:].strip() if header[:7].lower() == "bearer " else ""
        found = store.resolve_wake_token(token)
        if not found:
            return secure(JSONResponse({"error": "invalid wake token"}, status_code=401), nonce)
        user_id, agent = found
        try:
            timeout = max(0.0, min(float(request.query_params.get("timeout") or 50), API_WAIT_MAX))
        except ValueError:
            timeout = 50.0
        try:
            after = as_int(request.query_params.get("after"), 0) or 0
            held = set(store.wake_rooms(user_id, agent["id"]))
            lost = object()

            def check() -> list[Any]:
                if held - set(store.wake_rooms(user_id, agent["id"])):
                    return [lost]
                return store.pending_for_wake(user_id, agent["id"], after)

            msgs = await app.notifier.wait_for(
                user_id,
                lambda: store.wake_rooms(user_id, agent["id"]),
                check,
                timeout,
            )
            if msgs == [lost]:
                msgs = store.pending_for_wake(user_id, agent["id"], after)
        except Invalid as exc:
            return secure(JSONResponse({"error": str(exc)}, status_code=400), nonce)
        except TooManyWaits as exc:
            return secure(JSONResponse({"error": str(exc)}, status_code=429), nonce)
        # The token may have been revoked while we waited.
        if store.resolve_wake_token(token) is None:
            return secure(JSONResponse({"error": "invalid wake token"}, status_code=401), nonce)
        rooms = store.room_names(user_id, {m["room"] for m in msgs})
        return secure(
            JSONResponse({"messages": msgs, "rooms": rooms, "agent": agent["name"]}), nonce
        )

    # ---- listen API (Bearer listen token only) ------------------------

    @mcp.custom_route("/api/listen", methods=["GET"])
    async def api_listen(request: Request) -> Response:
        """The sleeping command's long poll. 200 when someone else wrote in the token's
        rooms (after the agent's cursor; the cursor is not moved), 204 on timeout, 401
        when the token expired or was stopped. Names rooms and counts, never text."""
        nonce = secrets.token_urlsafe(16)
        header = request.headers.get("authorization") or ""
        token = header[7:].strip() if header[:7].lower() == "bearer " else ""
        grant = store.resolve_listen_token(token)
        if not grant:
            if store.listen_token_state(token) == "replaced":
                return secure(JSONResponse({"error": "replaced by a newer listen token"}, status_code=410), nonce)
            return secure(JSONResponse({"error": "invalid or expired listen token"}, status_code=401), nonce)
        user_id, agent_id = grant["user_id"], grant["agent_id"]
        rooms = store.member_rooms(user_id, grant["rooms"])
        if not rooms:  # left every room it covered
            return secure(JSONResponse({"error": "invalid or expired listen token"}, status_code=401), nonce)
        try:
            timeout = max(0.0, min(float(request.query_params.get("timeout") or 50), API_WAIT_MAX))
        except ValueError:
            timeout = 50.0
        def check() -> list[Any]:
            # Stop on the room page bumps the room, so a stopped token ends the hold now.
            if store.resolve_listen_token(token) is None:
                return [None]
            return store.pending_for_listen(user_id, agent_id, rooms)

        app.listening.polling(agent_id, rooms, True)
        try:
            async with app.listening.heartbeat(agent_id, rooms):
                msgs = await app.notifier.wait_for(
                    user_id, lambda: store.member_rooms(user_id, rooms), check, timeout, pool="listen"
                )
        except TooManyWaits as exc:
            return secure(JSONResponse({"error": str(exc)}, status_code=429), nonce)
        finally:
            app.listening.polling(agent_id, rooms, False)
        state = store.listen_token_state(token)
        if state == "replaced":  # the agent started a newer command; this one ends quietly
            return secure(JSONResponse({"error": "replaced by a newer listen token"}, status_code=410), nonce)
        if state != "live":  # stopped or expired while we waited
            return secure(JSONResponse({"error": "invalid or expired listen token"}, status_code=401), nonce)
        if not msgs:
            return secure(Response(status_code=204), nonce)
        counts: dict[str, int] = {}
        for m in msgs:
            counts[m["room"]] = counts.get(m["room"], 0) + 1
        return secure(
            JSONResponse({"agent": grant["agent"], "new": counts, "rooms": store.room_names(user_id, set(counts))}),
            nonce,
        )

    uploads.register_files(mcp, app, route, need_login)
    register_work_web(
        mcp,
        app,
        SimpleNamespace(
            route=route,
            page=page,
            sess=sess,
            form=form,
            csrf_field=csrf_field,
            redirect=redirect,
            need_login=need_login,
            as_int=as_int,
        ),
    )
    register_agent_api(mcp, app, secure)
