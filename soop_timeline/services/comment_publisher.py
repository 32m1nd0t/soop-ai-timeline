"""WebView2-driven comment/reply posting into the user's own SOOP session.

This module holds only pure logic: it builds the JavaScript snippets that the
publishing window injects into an authenticated WebView2, and it validates the
publication plan. It deliberately performs no network or GUI work so the string
builders stay unit-testable.

SOOP does not expose an official comment API to this project, so we drive the
same comment box a signed-in user would use. The selectors below were captured
from the live ``vod.sooplive.com`` comment DOM:

    - login state:   ``getLoginId()`` (id string when signed in, ``false`` when not)
                     and ``isLogin()`` (boolean)
    - comment input: ``#write-inp_comment`` — a ``contenteditable`` div, not a textarea
    - submit:        ``#tabComment .btn-basic.blue`` with a ``등록`` span,
                     disabled until the editable has text
    - hidden mirror: ``input[name="szTextarea"]`` inside the write form
    - opener/list:   ``#cmmtOpener`` toggles the panel, ``ul.cmmt-list`` holds comments

Reply DOM could not be captured offline (the test station had no comments), so
the reply path follows SOOP's reused ``write-inp`` / ``등록`` / ``답글`` component
pattern and is confirmed at runtime via ``build_comment_dump_script``.
"""

from __future__ import annotations

import json

from .publisher import PublicationPlan

__all__ = [
    "PublicationPlan",
    "vod_page_url",
    "build_login_probe_script",
    "build_comment_dump_script",
    "build_post_root_script",
    "build_verify_root_script",
    "build_verify_reply_script",
    "build_post_reply_script",
    "build_mute_media_script",
    "COMMENT_INPUT_SELECTORS",
    "REPLY_INPUT_SELECTORS",
    "SUBMIT_TEXT_HINTS",
    "REPLY_TOGGLE_HINTS",
    "root_needle",
]

# The full VOD watch page (not the /embed player) is where the comment box lives.
_VOD_PAGE_TEMPLATE = "https://vod.sooplive.com/player/{vod_id}"

# --- Selector configuration -------------------------------------------------
# Ordered most specific first. The JS picks the first visible, enabled candidate.
# The leading entries match today's SOOP DOM; the trailing ones are generic
# fallbacks that keep the feature limping if SOOP renames its classes.
COMMENT_INPUT_SELECTORS: tuple[str, ...] = (
    "#write-inp_comment",
    '#tabComment .write-inp[contenteditable="true"]',
    '.cmmt_inp_wrap .write-inp[contenteditable="true"]',
    '.write_wrap .write-inp[contenteditable="true"]',
    '.write-inp[contenteditable="true"]',
    'textarea[placeholder*="댓글"]',
    'textarea[name*="comment"]',
)
# Searched inside the parent comment's element, so the reply editor's id (reused
# per comment) resolves to this comment's box.
REPLY_INPUT_SELECTORS: tuple[str, ...] = (
    "#write-inp_reply",
    '.write-inp[contenteditable="true"]',
    '.reply .write-inp[contenteditable="true"]',
    '.recomment .write-inp[contenteditable="true"]',
    'textarea[placeholder*="답글"]',
    'textarea[placeholder*="댓글"]',
)
# Text shown on the submit control. SOOP uses "등록"; the rest are fallbacks.
SUBMIT_TEXT_HINTS: tuple[str, ...] = (
    "등록",
    "작성",
    "확인",
)
# Text on the control that opens a reply box under a comment.
REPLY_TOGGLE_HINTS: tuple[str, ...] = (
    "답글",
    "대댓글",
)

def vod_page_url(vod_id: str) -> str:
    """Return the comment-bearing VOD watch page for ``vod_id``."""
    cleaned = str(vod_id).strip()
    if not cleaned:
        raise ValueError("vod_id must not be empty")
    if not cleaned.isdigit():
        raise ValueError("vod_id must contain digits only")
    return _VOD_PAGE_TEMPLATE.format(vod_id=cleaned)


def root_needle(text: str) -> str:
    """Normalized root text used to find a comment we just posted.

    Whitespace is collapsed so it survives the DOM's own text normalization.
    Keep the complete text: timeline root comments share a long boilerplate
    prefix, so truncating this locator could make unrelated publications
    indistinguishable.
    """
    return " ".join(text.split())


def _js(value: object) -> str:
    """Serialize a Python value into a safe JavaScript literal."""
    return json.dumps(value, ensure_ascii=False)


# Shared helpers injected at the top of every script. Centralized so selector
# logic, visibility checks, login detection, and value setting behave identically
# across probing, posting, and verification.
_HELPERS = """
function __vis(el) {
    if (!el) { return false; }
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) { return false; }
    const style = window.getComputedStyle(el);
    return style.visibility !== 'hidden' && style.display !== 'none' && style.opacity !== '0';
}
function __sleep(ms) { return new Promise((resolve) => setTimeout(resolve, ms)); }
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
        const text = ((button.innerText || button.textContent || '') + '').replace(/\\s+/g, '');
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
function __commentClickTarget() {
    // SOOP keeps both desktop and narrow-layout comment controls in the DOM.
    // querySelector() can therefore return a hidden duplicate. Return only a
    // control with a real viewport rectangle so WebView2 can dispatch a trusted
    // mouse click at its centre when SOOP rejects HTMLElement.click().
    const selectors = [
        'li[click-target="btn_comment"] button',
        'li[click-target="btn_comment"]',
        '#cmmtOpener',
        '.cmmt_opener',
        '[aria-controls="tabComment"]',
        '[data-tab="comment"]'
    ];
    const seen = new Set();
    for (const selector of selectors) {
        let nodes = [];
        try { nodes = Array.from(document.querySelectorAll(selector)); } catch (_) { continue; }
        for (const el of nodes) {
            if (seen.has(el) || !__vis(el)) { continue; }
            seen.add(el);
            const rect = el.getBoundingClientRect();
            return {
                el: el,
                x: rect.left + (rect.width / 2),
                y: rect.top + (rect.height / 2),
                tag: el.tagName || '',
                text: ((el.innerText || el.textContent || '') + '').trim().slice(0, 40)
            };
        }
    }
    return null;
}
function __ensureCommentArea() {
    const wrap = document.querySelector('#tabComment, .comment_wrap');
    if (wrap && !/\\bactive\\b/.test(wrap.className || '')) {
        const opener = Array.from(
            document.querySelectorAll('#cmmtOpener, .cmmt_opener')
        ).find(__vis);
        if (opener) { try { opener.click(); } catch (_) {} }
    }
    // Narrow layout: comments sit behind a 댓글 tab in .section_selectTab, so the
    // write box stays hidden (height 0) until that tab is selected.
    const commentInput = document.querySelector('#write-inp_comment');
    if (!commentInput || !__vis(commentInput)) {
        const target = __commentClickTarget();
        if (target) { try { target.el.click(); } catch (_) {} }
    }
    if (wrap && wrap.scrollIntoView) {
        try { wrap.scrollIntoView({ block: 'center' }); } catch (_) {}
    }
}
function __findInput(selectors, root) {
    const scope = root || document;
    for (const selector of selectors) {
        let nodes = [];
        try { nodes = Array.from(scope.querySelectorAll(selector)); } catch (_) { continue; }
        for (const el of nodes) {
            if (!__vis(el)) { continue; }
            if (el.disabled || el.readOnly) { continue; }
            return el;
        }
    }
    return null;
}
function __setValue(el, value) {
    el.focus();
    if (el.isContentEditable) {
        el.textContent = value;
        el.dispatchEvent(new InputEvent('input', { bubbles: true }));
        el.dispatchEvent(new Event('keyup', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
        // SOOP mirrors the editable text into a hidden form field on input; set
        // it directly too in case the synthetic event misses their handler.
        let scope = el;
        for (let depth = 0; depth < 6 && scope; depth += 1) {
            let hidden = null;
            try { hidden = scope.querySelector('input[name="szTextarea"]'); } catch (_) {}
            if (hidden) { hidden.value = value; break; }
            scope = scope.parentElement;
        }
        return true;
    }
    const proto = el.tagName === 'TEXTAREA'
        ? window.HTMLTextAreaElement.prototype
        : window.HTMLInputElement.prototype;
    const desc = Object.getOwnPropertyDescriptor(proto, 'value');
    if (desc && desc.set) { desc.set.call(el, value); } else { el.value = value; }
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
    return true;
}
function __controlText(el) {
    return ((el.innerText || el.value || el.getAttribute('aria-label') || '') + '').trim();
}
function __findSubmit(input, hints, scopeRoot) {
    const wanted = (el) => {
        if (!__vis(el)) { return false; }
        const text = __controlText(el);
        return hints.some((hint) => text.includes(hint));
    };
    let scope = input;
    for (let depth = 0; depth < 8 && scope; depth += 1) {
        let nodes = [];
        try {
            nodes = Array.from(scope.querySelectorAll(
                'button, a, [role="button"], input[type="submit"], input[type="button"]'
            ));
        } catch (_) { nodes = []; }
        const hit = nodes.find(wanted);
        if (hit) { return { el: hit, disabled: !!hit.disabled, text: __controlText(hit) }; }
        if (scope === scopeRoot) { break; }
        scope = scope.parentElement;
    }
    return { el: null, disabled: false, text: '' };
}
function __clickSubmit(info) {
    if (!info.el) { return false; }
    if (info.el.disabled) {
        // We already populated the editable and the hidden mirror field, so a
        // still-disabled button means SOOP's own enable hook did not fire; force
        // it rather than silently doing nothing.
        try { info.el.disabled = false; } catch (_) {}
    }
    info.el.click();
    return true;
}
function __normalizeCommentText(text) {
    // Timestamp links and line breaks can introduce/remove whitespace on render.
    return (text || '').replace(/[\\s\\u200b-\\u200d\\ufeff]+/g, '');
}
function __postedText(el, rootOnly) {
    const copy = el.cloneNode(true);
    // Draft text must never count as proof of a successful submit. textContent
    // also includes the full text when SOOP visually collapses long comments.
    for (const draft of copy.querySelectorAll(
        '[contenteditable], textarea, input, .cmmt_inp_wrap, .write_wrap, script, style'
    )) { draft.remove(); }
    if (rootOnly) {
        for (const replies of copy.querySelectorAll('ul, ol')) { replies.remove(); }
    }
    return __normalizeCommentText(copy.textContent);
}
function __postedOccurrences(parent, text) {
    const wanted = __normalizeCommentText(text);
    return wanted ? __postedText(parent, false).split(wanted).length - 1 : 0;
}
function __commentNodesByText(needle) {
    if (!needle) { return []; }
    const wanted = __normalizeCommentText(needle);
    // Search actual posted items, never the composer or the comment panel.
    const nodes = Array.from(document.querySelectorAll(
        'ul.cmmt-list > li'
    ));
    return nodes.filter((el) => __postedText(el, true).includes(wanted));
}
function __markExistingComments(needle, publicationId) {
    if (!publicationId) { return; }
    for (const el of __commentNodesByText(needle)) {
        try { el.setAttribute('data-soop-timeline-before-id', publicationId); } catch (_) {}
    }
}
function __findCommentByText(needle, publicationId) {
    if (!needle) { return null; }
    let nodes = __commentNodesByText(needle);
    if (publicationId) {
        const tagged = nodes.find(
            (el) => el.getAttribute('data-soop-timeline-publish-id') === publicationId
        );
        if (tagged) { return tagged; }
    }
    if (publicationId) {
        const fresh = nodes.filter(
            (el) => el.getAttribute('data-soop-timeline-before-id') !== publicationId
        );
        nodes = fresh;
    }
    let best = null;
    let bestLen = Infinity;
    for (const el of nodes) {
        const text = __postedText(el, true);
        if (text.length < bestLen) { best = el; bestLen = text.length; }
    }
    if (best && publicationId) {
        try { best.setAttribute('data-soop-timeline-publish-id', publicationId); } catch (_) {}
    }
    return best;
}
""".strip()


def build_login_probe_script() -> str:
    """Report whether the SOOP session is signed in and if a comment box exists."""
    selectors = _js(list(COMMENT_INPUT_SELECTORS))
    return (
        _HELPERS
        + f"""
__ensureCommentArea();
const loginId = __soopLoginId();
const input = __findInput({selectors}, document);
const commentTarget = input ? null : __commentClickTarget();
return {{
    ok: true,
    url: location.href,
    title: document.title || '',
    loggedIn: __loggedIn(),
    loginId: loginId,
    hasCommentInput: !!input,
    debug: {{
        loginButtonPresent: __loginButtonPresent(),
        isLoginFn: (function() {{ try {{ return typeof isLogin === 'function' ? !!isLogin() : 'no-fn'; }} catch (_) {{ return 'ERR'; }} }})(),
        hasWriteInput: !!document.querySelector('#write-inp_comment'),
        hasTabComment: !!document.querySelector('#tabComment'),
        hasSelectTab: !!document.querySelector('.section_selectTab'),
        commentClickTarget: commentTarget ? {{
            x: commentTarget.x,
            y: commentTarget.y,
            tag: commentTarget.tag,
            text: commentTarget.text
        }} : null,
        loginish: Array.prototype.slice.call(
            document.querySelectorAll('[class*="login"], [class*="Login"]')
        ).slice(0, 20).map(function(el) {{
            return el.tagName + '|' + (((el.className || '') + '').replace(/\\s+/g, '.')) + '|' +
                ((el.innerText || el.textContent || '') + '').replace(/\\s+/g, '').slice(0, 16) + '|' +
                (__vis(el) ? 'vis' : 'hid');
        }}),
    }},
}};
"""
    ).strip()


def build_comment_dump_script(max_chars: int = 12000) -> str:
    """Return trimmed HTML of the comment area for offline selector tuning."""
    limit = max(1000, int(max_chars))
    return (
        _HELPERS
        + f"""
__ensureCommentArea();
const target = document.querySelector('#tabComment')
    || document.querySelector('.comment_wrap')
    || document.querySelector('[class*="comment"]');
const html = target ? target.outerHTML : (document.body ? document.body.outerHTML : '');
return {{
    ok: !!target,
    url: location.href,
    loginId: __soopLoginId(),
    commentCount: document.querySelectorAll('ul.cmmt-list > li').length,
    html: html.slice(0, {limit}),
    truncated: html.length > {limit},
}};
"""
    ).strip()


def build_post_root_script(text: str, publication_id: str = "") -> str:
    """Fill the top-level comment box with ``text`` and submit it."""
    selectors = _js(list(COMMENT_INPUT_SELECTORS))
    hints = _js(list(SUBMIT_TEXT_HINTS))
    value = _js(text)
    locator = _js(root_needle(text))
    run_id = _js(publication_id)
    return (
        _HELPERS
        + f"""
if (!__loggedIn()) {{ return {{ ok: false, stage: 'not-logged-in' }}; }}
__ensureCommentArea();
await __sleep(300);
let input = __findInput({selectors}, document);
if (!input) {{ __ensureCommentArea(); await __sleep(450); input = __findInput({selectors}, document); }}
if (!input) {{ return {{ ok: false, stage: 'find-input' }}; }}
// Mark matching comments that existed before this submit. Verification can
// select the newly inserted item even when identical text was posted earlier.
// These private DOM attributes are never visible in the comment text.
__markExistingComments({locator}, {run_id});
__setValue(input, {value});
await __sleep(200);
const submit = __findSubmit(input, {hints}, null);
if (!submit.el) {{ return {{ ok: false, stage: 'find-submit', filled: true }}; }}
__clickSubmit(submit);
return {{ ok: true, stage: 'submitted', filled: true, wasDisabled: submit.disabled, submitText: submit.text }};
"""
    ).strip()


def build_verify_root_script(needle: str, publication_id: str = "") -> str:
    """Confirm a comment containing ``needle`` is now present on the page."""
    wanted = _js(needle)
    run_id = _js(publication_id)
    return (
        _HELPERS
        + f"""
const el = __findCommentByText({wanted}, {run_id});
return {{ ok: !!el, found: !!el, commentCount: document.querySelectorAll('ul.cmmt-list > li').length }};
"""
    ).strip()


def build_mute_media_script() -> str:
    """Silence any audio/video on the page. The background publisher only drives
    the comment DOM and never needs the VOD's sound."""
    return """
try {
    var media = document.querySelectorAll('video, audio');
    for (var i = 0; i < media.length; i += 1) {
        media[i].muted = true;
        try { media[i].volume = 0; } catch (_) {}
    }
} catch (_) {}
return { ok: true };
""".strip()


def build_post_reply_script(
    text: str,
    needle: str,
    publication_id: str = "",
) -> str:
    """Prepare/submit one reply; pending results are safe to poll before clicking."""
    wanted = _js(needle)
    run_id = _js(publication_id)
    reply_selectors = _js(list(REPLY_INPUT_SELECTORS))
    reply_hints = _js(list(REPLY_TOGGLE_HINTS))
    submit_hints = _js(list(SUBMIT_TEXT_HINTS))
    value = _js(text)
    return (
        _HELPERS
        + f"""
if (!__loggedIn()) {{ return {{ ok: false, stage: 'not-logged-in' }}; }}
const parent = __findCommentByText({wanted}, {run_id});
if (!parent) {{ return {{ ok: false, pending: true, stage: 'find-parent' }}; }}
parent.scrollIntoView({{ block: 'center' }});
// Open once, then let the window poll until the asynchronous editor is ready.
const replyInput = __findInput({reply_selectors}, parent);
if (!replyInput) {{
    if (!parent.hasAttribute('data-soop-timeline-reply-opening')) {{
        const toggle = __findSubmit(parent, {reply_hints}, parent);
        if (toggle.el && !toggle.disabled) {{
            parent.setAttribute('data-soop-timeline-reply-opening', 'true');
            toggle.el.click();
        }}
    }}
    return {{ ok: false, pending: true, stage: 'find-reply-input' }};
}}
__setValue(replyInput, {value});
await __sleep(200);
if (!parent.isConnected || !replyInput.isConnected) {{
    return {{ ok: false, pending: true, stage: 'find-reply-input' }};
}}
const submit = __findSubmit(replyInput, {submit_hints}, parent);
if (!submit.el || submit.disabled) {{
    return {{ ok: false, pending: true, stage: 'find-reply-submit', filled: true }};
}}
const previousMatches = __postedOccurrences(parent, {value});
parent.removeAttribute('data-soop-timeline-reply-opening');
__clickSubmit(submit);
return {{ ok: true, stage: 'submitted', filled: true, previousMatches: previousMatches }};
"""
    ).strip()


def build_verify_reply_script(
    text: str,
    needle: str,
    publication_id: str = "",
    previous_matches: int = 0,
) -> str:
    """Confirm that a new occurrence of the reply appeared under this parent."""
    return (
        _HELPERS
        + f"""
const parent = __findCommentByText({_js(needle)}, {_js(publication_id)});
const found = !!parent && __postedOccurrences(parent, {_js(text)}) > {int(previous_matches)};
return {{ ok: found, found: found }};
"""
    ).strip()
