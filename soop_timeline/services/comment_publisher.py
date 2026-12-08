"""Post through SOOP's own web requests inside the signed-in WebView2.

Protocol checked against the live player on 2026-12-08:
https://static.sooplive.com/build/vodplayer-view/build/static/js/main.d43f1db0.js
https://static.sooplive.com/build/vodplayer-view/build/static/js/178.ab71c7ee.chunk.js
Module 9422 uses credentialed form POSTs to bbs_memo_action.php. Both roots and
replies use szAction=write; nParentCommentNo=0 creates a root. CHANNEL.RESULT
must be positive before proceeding. The player refreshes with get/get_reply.
We obtain the new root's p_comment_no from the authenticated JSON list, never
from rendered comment elements. Cookies stay in the browser's session.
"""
from __future__ import annotations

import json

from .publisher import PublicationPlan


def vod_page_url(vod_id: str) -> str:
    cleaned = str(vod_id).strip()
    if not cleaned or not cleaned.isdigit():
        raise ValueError("vod_id must contain digits only")
    return f"https://vod.sooplive.com/player/{cleaned}"


def _js(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


_LOGIN_HELPERS = r"""
function __vis(el) {
    if (!el) { return false; }
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) { return false; }
    const style = window.getComputedStyle(el);
    return style.visibility !== 'hidden' && style.display !== 'none' && style.opacity !== '0';
}
function __soopLoginId() {
    try {
        if (typeof getLoginId === 'function') {
            const id = getLoginId();
            if (id) { return String(id); }
        }
    } catch (_) {}
    return '';
}
function __loginButtonPresent() {
    // Only SOOP's real header sign-in control marks a logged-out session. Broad
    // class matching wrongly caught logged-in menu items, so require the exact
    // `btn-login` class AND visible "로그인" text (never a "로그아웃" control).
    const buttons = document.querySelectorAll('.btn-login, .btn_login');
    for (const button of buttons) {
        if (!__vis(button)) { continue; }
        const text = ((button.innerText || button.textContent || '') + '').replace(/\s+/g, '');
        if (text.indexOf('로그인') >= 0 && text.indexOf('로그아웃') < 0) { return true; }
    }
    return false;
}
function __loggedIn() {
    if (__soopLoginId()) { return true; }
    try { if (typeof isLogin === 'function' && isLogin()) { return true; } } catch (_) {}
    // SOOP's auth ticket cookie is httpOnly, so isLogin()/getLoginId() read empty
    // even inside an authenticated session (the profile menu still renders). Fall
    // back to the DOM: treat as logged out only when the header sign-in button is
    // visible; otherwise, once the comment chrome has rendered, assume signed in.
    if (__loginButtonPresent()) { return false; }
    return !!document.querySelector('#write-inp_comment, #tabComment, .section_selectTab');
}
"""

_API_HELPERS = r"""
const __endpoint = 'https://stbbs.sooplive.com/api/bbs_memo_action.php';
function __failure(stage, message = '') { return {ok: false, stage, message}; }
function __validId(value) { return /^[1-9][0-9]*$/.test(String(value || '')); }
function __onVod(vodId) {
    return location.origin === 'https://vod.sooplive.com' &&
        location.pathname.split('/')[2] === String(vodId);
}
function __active(state) {
    return state && !state.cancelled && __onVod(state.vodId);
}
async function __request(url, params) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 25000);
    try {
        const response = await fetch(url, {
            method: 'POST', credentials: 'include', cache: 'no-store',
            headers: {'Content-Type': 'application/x-www-form-urlencoded'},
            body: new URLSearchParams(params).toString(), signal: controller.signal
        });
        if (!response.ok) { throw new Error('HTTP ' + response.status); }
        return await response.json();
    } finally { clearTimeout(timer); }
}
function __channel(response) {
    const channel = response && response.CHANNEL;
    if (!channel || !Number.isFinite(Number(channel.RESULT))) {
        throw new Error('Invalid comment response');
    }
    return channel;
}
function __rejected(channel) {
    // The message is displayed as plain text, never evaluated or used as HTML.
    return __failure('server-rejected', String(channel.MSG || 'SOOP에서 등록을 거절했습니다.').slice(0, 500));
}
async function __list(state) {
    const channel = __channel(await __request(__endpoint, {
        ...state.context, szAction: 'get', nPageNo: 1, nOrderNo: 1,
        nVod: 1, nLastNo: 0
    }));
    if (Number(channel.RESULT) < 1) { throw new Error('Comment list rejected'); }
    if (!channel.DATA || !Array.isArray(channel.DATA.list_data)) {
        throw new Error('Missing comment list');
    }
    return channel.DATA;
}
function __plain(html) {
    // Parse only the server response in an inert document. No page selectors,
    // layout, collapsed text, pagination widgets or scroll positions involved.
    const doc = new DOMParser().parseFromString(String(html || ''), 'text/html');
    for (const image of doc.querySelectorAll('img')) {
        image.replaceWith(doc.createTextNode(image.getAttribute('alt') || ''));
    }
    return __normalize(doc.body.textContent);
}
function __normalize(text) { return String(text || '').replace(/[\s\u200b-\u200d\ufeff]+/g, ''); }
function __content(text) {
    // The player escapes text through innerHTML, then converts <br> back to
    // newlines before sending szContent. Do not inflate long blocks with tags.
    return text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
        .replace(/\r\n?/g, '\n');
}
async function __write(state, text, parentId) {
    if (!__active(state)) { return __failure('cancelled'); }
    try {
        const channel = __channel(await __request(__endpoint, {
            ...state.context, szAction: 'write', szContent: __content(text),
            szCommentPhoto: '', nCommentPhotoType: 1,
            nParentCommentNo: parentId, szFileType: state.fileType
        }));
        if (Number(channel.RESULT) < 1) { return __rejected(channel); }
        return {ok: true, stage: 'confirmed'};
    } catch (_) {
        // A write can have reached the server even when its response is lost.
        // Never retry it or fall back to clicking the page's submit button.
        return __failure('write-uncertain');
    }
}
const __runs = window.__soopTimelinePublications ||
    (window.__soopTimelinePublications = Object.create(null));
"""


def build_login_probe_script() -> str:
    return _LOGIN_HELPERS + r"""
return {
    ok: true, url: location.href, loggedIn: __loggedIn(), loginId: __soopLoginId(),
    pageReady: typeof isLogin === 'function' ||
        !!document.querySelector('#tabComment, .section_selectTab')
};
"""


def build_post_root_script(text: str, publication_id: str, vod_id: str) -> str:
    vod_page_url(vod_id)
    return _API_HELPERS + f"""
const runId = {_js(publication_id)};
const vodId = {_js(str(vod_id))};
const text = {_js(text)};
if (!__onVod(vodId)) {{ return __failure('wrong-page'); }}
if (!text.trim() || text.length > 5000) {{ return __failure('invalid-content'); }}
let state = __runs[runId];
if (state) {{ return state.rootRequest ? await state.rootRequest : __failure('cancelled'); }}
state = __runs[runId] = {{vodId, cancelled: false, text, replies: Object.create(null)}};
state.rootRequest = (async () => {{
    try {{
        const response = await __request('https://api.m.sooplive.com/station/video/a/view', {{
            nTitleNo: vodId, nApiLevel: 11, nPlaylistIdx: 0
        }});
        const vod = response && response.data;
        if (Number(response.result) !== 1 || !vod || String(vod.title_no) !== vodId ||
                !__validId(vod.station_no) || !__validId(vod.bbs_no) || !vod.bj_id || !vod.file_type) {{
            return __failure('vod-info');
        }}
        state.context = {{nStationNo: vod.station_no, nBbsNo: vod.bbs_no,
            nTitleNo: vodId, bj_id: vod.bj_id, nBoardType: 105}};
        state.fileType = vod.file_type;
        const before = await __list(state);
        if (before.auth_data && before.auth_data.bCommentYn === false) {{
            return __failure('server-rejected', String(before.auth_data.szCommentMsg || '댓글 작성이 허용되지 않습니다.'));
        }}
        state.beforeIds = new Set(before.list_data.map(row => String(row.p_comment_no)));
        state.lastId = before.list_data.reduce((max, row) =>
            __validId(row.p_comment_no) && BigInt(row.p_comment_no) > max ? BigInt(row.p_comment_no) : max, 0n);
    }} catch (_) {{ return __failure('prepare-request'); }}
    const result = await __write(state, text, 0);
    state.rootAccepted = result.ok;
    return result;
}})();
return await state.rootRequest;
"""


def build_verify_root_script(publication_id: str) -> str:
    return _API_HELPERS + f"""
const state = __runs[{_js(publication_id)}];
if (!__active(state) || !state.rootAccepted) {{ return __failure('missing-publication'); }}
if (state.parentId) {{ return {{ok: true, found: true, parentId: state.parentId}}; }}
try {{
    const data = await __list(state);
    const candidates = data.list_data.filter(row =>
        __validId(row.p_comment_no) && BigInt(row.p_comment_no) > state.lastId &&
        !state.beforeIds.has(String(row.p_comment_no)) && row.is_modify_yn === 'Y' &&
        String(row.title_no) === state.vodId && __plain(row.comment) === __normalize(state.text));
    if (candidates.length !== 1) {{ return {{ok: true, found: false}}; }}
    state.parentId = String(candidates[0].p_comment_no);
    return {{ok: true, found: true, parentId: state.parentId}};
}} catch (_) {{ return {{ok: false, found: false, stage: 'read-request'}}; }}
"""


def build_post_reply_script(
    text: str, parent_id: str, publication_id: str, reply_index: int
) -> str:
    return _API_HELPERS + f"""
const state = __runs[{_js(publication_id)}];
const parentId = {_js(parent_id)};
const index = {_js(reply_index)};
const text = {_js(text)};
if (!__active(state) || !__validId(parentId) || state.parentId !== parentId) {{
    return __failure('missing-parent');
}}
if (!text.trim() || text.length > 5000) {{ return __failure('invalid-content'); }}
if (!Number.isInteger(index) || index < 1) {{ return __failure('reply-order'); }}
// Re-evaluating this script returns the same promise, including an uncertain
// result. It cannot submit the same block twice within this publication.
if (state.replies[index]) {{ return await state.replies[index]; }}
if (index > 1) {{
    const previous = state.replies[index - 1];
    if (!previous || !(await previous).ok) {{ return __failure('reply-order'); }}
}}
if (state.replies[index]) {{ return await state.replies[index]; }}
state.replies[index] = __write(state, text, parentId);
return await state.replies[index];
"""


def build_cancel_publish_script(publication_id: str) -> str:
    return f"""
const runs = window.__soopTimelinePublications || (window.__soopTimelinePublications = Object.create(null));
const key = {_js(publication_id)};
const state = runs[key] || (runs[key] = {{}});
state.cancelled = true;
return {{ok: true}};
"""


def build_comment_dump_script(max_chars: int = 12000) -> str:
    limit = max(1000, int(max_chars))
    return f"""
const area = document.querySelector('#tabComment, .comment_wrap');
const html = area ? area.outerHTML : '';
return {{html: html.slice(0, {limit}), truncated: html.length > {limit},
    commentCount: document.querySelectorAll('ul.cmmt-list > li').length}};
"""


def build_mute_media_script() -> str:
    return """
for (const media of document.querySelectorAll('video, audio')) {
    media.muted = true;
    try { media.volume = 0; } catch (_) {}
}
return {ok: true};
"""
