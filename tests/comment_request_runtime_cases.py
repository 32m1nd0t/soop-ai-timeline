"""Execute the actual injected scripts with Chromium and a fake SOOP server.

No network request or real comment is sent. DOMParser is the real browser parser;
the page deliberately has no comment controls or rendered comment list.
"""
import json
import os
import unittest

from PySide6.QtCore import QEventLoop, QTimer, QUrl
from PySide6.QtWidgets import QApplication
from PySide6.QtWebEngineCore import QWebEnginePage

from soop_timeline.services.comment_publisher import (
    build_cancel_publish_script,
    build_post_reply_script,
    build_post_root_script,
    build_verify_root_script,
)


class ScriptPage(QWebEnginePage):
    result_handler = None

    def javaScriptConsoleMessage(self, level, message, line, source):
        if message.startswith("TEST_RESULT:") and self.result_handler:
            self.result_handler(json.loads(message[len("TEST_RESULT:"):]))


class CommentRequestRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])
        cls.page = ScriptPage()
        loop = QEventLoop()
        cls.page.loadFinished.connect(loop.quit)
        cls.page.setHtml("<html><body>No comment controls</body></html>", QUrl("https://vod.sooplive.com/player/123"))
        QTimer.singleShot(10000, loop.quit)
        loop.exec()

    @classmethod
    def tearDownClass(cls):
        cls.page.deleteLater()
        cls.app.processEvents()

    def run_scenario(self, scenario):
        text = "공지: 한글 & <문자>\n00:01:00 시작 😀"
        scripts = {
            "root": build_post_root_script(text, "run", "123"),
            "verify": build_verify_root_script("run"),
            "reply": build_post_reply_script("대댓글 1", "101", "run", 1),
            "reply2": build_post_reply_script("대댓글 2", "101", "run", 2),
            "wrongParent": build_post_reply_script("대댓글", "999", "run", 1),
            "cancel": build_cancel_publish_script("run"),
        }
        prelude = r"""
window.__soopTimelinePublications = undefined;
const scripts = SCRIPTS;
const execute = key => new (Object.getPrototypeOf(async function(){}).constructor)(scripts[key])();
const calls = [];
const assert = (value, msg) => { if (!value) throw new Error(msg); };
const oldRow = {p_comment_no: '100', title_no: '123', is_modify_yn: 'Y',
    comment: '공지: 한글 &amp; &lt;문자&gt;<br />\n<a>00:01:00</a> 시작 😀'};
const newRow = {...oldRow, p_comment_no: '101'};
let rows = [oldRow];
let accepted = false;
let delayed = false;
let reject = false;
let uncertain = false;
let malformed = false;
let deny = false;
let gate = null;
window.fetch = async (url, options) => {
    const params = Object.fromEntries(new URLSearchParams(options.body));
    calls.push({url, options, params});
    assert(options.credentials === 'include', 'must use browser credentials');
    if (url === 'https://api.m.sooplive.com/station/video/a/view') {
        if (gate) await gate;
        return {ok:true, json:async () => ({result:1, data:{title_no:123, station_no:7,
            bbs_no:8, bj_id:'streamer', file_type:'REVIEW'}})};
    }
    assert(url === 'https://stbbs.sooplive.com/api/bbs_memo_action.php', 'unexpected URL');
    if (params.szAction === 'get') {
        return {ok:true, json:async () => ({CHANNEL:{RESULT:1, DATA:{
            list_data:accepted && !delayed ? rows.concat(newRow) : rows,
            auth_data:{bCommentYn: !deny, szCommentMsg:'작성 제한'}
        }}})};
    }
    assert(params.szAction === 'write', 'unexpected action');
    if (uncertain) throw new Error('response lost after write');
    if (malformed) return {ok:true, json:async () => ({unexpected:true})};
    if (!reject) accepted = true;
    return {ok:true, json:async () => ({CHANNEL:{RESULT:reject ? -1 : 1, MSG:'서버 거절'}})};
};
const writes = () => calls.filter(c => c.params.szAction === 'write');
""".replace("SCRIPTS", json.dumps(scripts, ensure_ascii=False))
        body = prelude + "\n" + scenario
        script = "(async () => { try {\n" + body + "\nconsole.log('TEST_RESULT:' + JSON.stringify({ok:true}));" + \
            "} catch (e) { console.log('TEST_RESULT:' + JSON.stringify({ok:false,error:String(e)})); } })();"
        results = []
        loop = QEventLoop()
        self.page.result_handler = lambda value: (results.append(value), loop.quit())
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(loop.quit)
        timer.start(10000)
        self.page.runJavaScript(script)
        loop.exec()
        timer.stop()
        self.page.result_handler = None
        self.assertTrue(results, "Injected JavaScript timed out")
        self.assertTrue(results[0]["ok"], results[0].get("error"))

    def test_no_dom_root_id_then_sequential_replies_and_no_duplicates(self):
        self.run_scenario(r"""
assert((await execute('root')).ok, 'root write failed');
assert(writes().length === 1, 'one root write');
assert(writes()[0].params.nParentCommentNo === '0', 'root parent must be zero');
assert(writes()[0].params.szContent.includes('&lt;문자&gt;\n'), 'escape text and preserve lines');
assert((await execute('verify')).parentId === '101', 'must select new own root, not duplicate old text');
assert((await execute('reply')).ok, 'reply failed');
assert((await execute('reply')).ok, 'cached reply result');
await Promise.all([execute('reply2'), execute('reply2')]);
assert(writes().length === 3, 'one write per block even when evaluated twice');
assert(writes().slice(1).every(c => c.params.nParentCommentNo === '101'), 'all replies target same root ID');
""")

    def test_slow_list_is_read_again_without_reposting_root(self):
        self.run_scenario(r"""
delayed = true;
await execute('root');
assert(!(await execute('verify')).found, 'root not in list yet');
assert(!(await execute('reply')).ok, 'no reply before parent confirmed');
delayed = false;
assert((await execute('verify')).parentId === '101', 'eventual list update');
await execute('root');
assert(writes().length === 1, 'polling must never repost root');
""")

    def test_other_authors_or_ambiguous_matches_cannot_become_parent(self):
        self.run_scenario(r"""
await execute('root');
newRow.is_modify_yn = 'N';
assert(!(await execute('verify')).found, 'other author cannot match');
newRow.is_modify_yn = 'Y';
rows.push({...newRow, p_comment_no:'102'});
assert(!(await execute('verify')).found, 'ambiguous parent must stop');
assert(!(await execute('wrongParent')).ok, 'arbitrary parent must stop');
assert(writes().length === 1, 'no accidental replies');
""")

    def test_rejected_reply_stops_chain(self):
        self.run_scenario(r"""
await execute('root'); await execute('verify'); reject = true;
assert((await execute('reply')).stage === 'server-rejected', 'report server rejection');
assert(!(await execute('reply2')).ok, 'no next reply after rejection');
assert(writes().length === 2, 'only root and rejected reply attempted');
""")

    def test_lost_or_invalid_write_response_never_retries(self):
        for flag in ("uncertain", "malformed"):
            with self.subTest(flag=flag):
                self.run_scenario(flag + r""" = true;
assert((await execute('root')).stage === 'write-uncertain', 'unknown result');
await execute('root');
assert(!(await execute('verify')).ok, 'no accepted root');
assert(writes().length === 1, 'must not retry uncertain writes');
""")

    def test_cancel_during_preflight_prevents_write(self):
        self.run_scenario(r"""
let release;
gate = new Promise(resolve => {release = resolve;});
const root = execute('root');
await execute('cancel'); release();
assert(!(await root).ok, 'cancel preflight');
assert(writes().length === 0, 'cancel before write');
""")

    def test_comment_permission_is_respected(self):
        self.run_scenario(r"""
deny = true;
assert((await execute('root')).stage === 'server-rejected', 'permission denied');
assert(writes().length === 0, 'do not post to closed comments');
""")

    def test_full_length_blocks_preserve_text_and_parent(self):
        root = build_post_root_script("가\n" * 2500, "run", "123")
        reply = build_post_reply_script("나\n" * 2500, "101", "run", 1)
        self.run_scenario(
            "scripts.root = " + json.dumps(root) + ";\n"
            "scripts.reply = " + json.dumps(reply) + ";\n" + r"""
newRow.comment = '가<br />\n'.repeat(2500);
assert((await execute('root')).ok, '5000 character root');
assert((await execute('verify')).parentId === '101', 'full root found in API data');
assert((await execute('reply')).ok, '5000 character reply');
assert(writes().length === 2, 'both full blocks sent');
assert(writes()[0].params.szContent === '가\n'.repeat(2500), 'root not truncated or expanded');
assert(writes()[1].params.szContent === '나\n'.repeat(2500), 'reply not truncated or expanded');
""")
