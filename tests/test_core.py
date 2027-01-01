# -*- coding: utf-8 -*-
"""核心逻辑最小回归测试（仅标准库，不打包进成品）。

运行：python -m unittest discover -s tests -v
"""

import ast
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import ai_llm         # noqa: E402
import store          # noqa: E402
import update_check   # noqa: E402
import updater        # noqa: E402


class TestSystemJudgement(unittest.TestCase):
    """系统提示判定：is_system_row / NOT_SYS_SQL / touch_group_last 口径一致。"""

    SAMPLES = [
        # (recall, type, sender_id, extra, 是否系统提示)
        (0, 1, "12345", "{}", False),
        (1, 1, "12345", "{}", True),
        (0, 100, "12345", None, True),
        (0, 322, "12345", None, True),
        (0, 344, "12345", None, True),
        (0, 1, "5394206608", None, True),
        (0, 1, "12345", '{"sys_type": 1}', True),
        (0, 1, "12345", '{"sys_type": 0}', False),
        (0, 1, "12345", {"sys_type": 2}, True),
        (None, None, None, None, False),
    ]

    def test_is_system_row_matches_sql(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE t (recall, type, sender_id, extra)")
        for recall, typ, sid, extra, expected in self.SAMPLES:
            with self.subTest(recall=recall, type=typ, extra=extra):
                self.assertEqual(store.is_system_row(recall, typ, sid, extra), expected)
                conn.execute("DELETE FROM t")
                conn.execute("INSERT INTO t VALUES (?,?,?,?)",
                             (recall, typ, sid, extra if not isinstance(extra, dict)
                              else json.dumps(extra)))
                sql_sys = not bool(conn.execute(
                    "SELECT 1 FROM t WHERE " + store.NOT_SYS_SQL).fetchone())
                self.assertEqual(sql_sys, expected)
        # 非法 JSON 不应让 Python 端判定崩溃
        self.assertFalse(store.is_system_row(0, 1, "12345", "{bad json"))

    def test_touch_group_last_recognizes_extra_sys_type(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE groups (group_id TEXT PRIMARY KEY, last_mid TEXT, "
                     "last_msg_at REAL, last_preview TEXT)")
        conn.execute("CREATE TABLE messages (group_id TEXT, msg_key TEXT, recall INTEGER, "
                     "type INTEGER, sender_id TEXT, extra TEXT)")
        conn.execute("INSERT INTO groups VALUES ('g1', '9', 100.0, '上一条真实消息')")
        conn.execute("INSERT INTO messages VALUES ('g1', '10', 0, 1, '12345', "
                     "'{\"sys_type\": 1}')")
        changed = store.touch_group_last(conn, "g1", "10", 200.0, "系统播报正文")
        self.assertTrue(changed)
        row = conn.execute("SELECT last_mid, last_preview FROM groups WHERE group_id='g1'").fetchone()
        self.assertEqual(row["last_mid"], "10")
        self.assertEqual(row["last_preview"], "上一条真实消息")


class TestUpdateCheck(unittest.TestCase):
    def test_cache_recomputed_on_version_change(self):
        mem = {}
        orig_get, orig_set = store.get_meta, store.set_meta
        store.get_meta = lambda c, k: mem.get(k)
        store.set_meta = lambda c, k, v: mem.__setitem__(k, v)
        try:
            conn = object()
            old = {"ok": True, "status": "ok", "current": "1.3.0", "latest": "v1.3.1",
                   "available": True, "notes": "x", "asset_url": "u", "asset_size": 1,
                   "cached": False}
            update_check._cache_write(conn, old)
            hit = update_check._cache_read(conn, "1.3.0")
            self.assertTrue(hit and hit["available"] is True)
            hit = update_check._cache_read(conn, "1.3.1")
            self.assertTrue(hit and hit["current"] == "1.3.1"
                            and hit["available"] is False)
        finally:
            store.get_meta, store.set_meta = orig_get, orig_set

    def test_pick_asset_prefers_release_zip(self):
        assets = [
            {"name": "weibochat-1.3.2.zip", "browser_download_url": "SRC", "size": 1},
            {"name": "weibochat v1.3.2.zip", "browser_download_url": "PKG", "size": 2},
        ]
        self.assertEqual(update_check._pick_asset(assets)[1], "PKG")
        self.assertEqual(update_check._pick_asset([{"name": "a.7z"}])[1], None)

    def test_version_compare(self):
        self.assertTrue(update_check._newer("v1.3.1", "1.3.0"))
        self.assertFalse(update_check._newer("v1.3.1", "1.3.1"))
        self.assertFalse(update_check._newer("bad", "1.3.0"))


class TestAiThinkingParams(unittest.TestCase):
    def test_off_disables_thinking_for_all_siliconflow_models(self):
        base = "https://api.siliconflow.cn/v1"
        self.assertEqual(
            ai_llm._thinking_params({"base_url": base, "model": "tencent/Hy4.1-flash",
                                     "thinking_level": "off"}),
            {"enable_thinking": False})
        self.assertEqual(
            ai_llm._thinking_params({"base_url": base, "model": "Qwen/Qwen3.5-35B-A3B",
                                     "thinking_level": "off"}),
            {"enable_thinking": False})
        # 开思考对 Qwen3 走 thinking_budget
        self.assertEqual(
            ai_llm._thinking_params({"base_url": base, "model": "Qwen/Qwen3.5-35B-A3B",
                                     "thinking_level": "medium"}),
            {"enable_thinking": True, "thinking_budget": 1024})
        # 无强度档位的模型：旧配置里的 medium 收敛为 off，并显式关闭默认思考
        self.assertEqual(
            ai_llm._thinking_params({"base_url": base, "model": "tencent/Hy4.1-flash",
                                     "thinking_level": "medium"}),
            {"enable_thinking": False})
        # 其他服务商不发送硅基流动专有参数
        self.assertEqual(
            ai_llm._thinking_params({"base_url": "https://api.deepseek.com/v1",
                                     "model": "tencent/Hy4.1-flash",
                                     "thinking_level": "off"}),
            {})

    def test_capability_matrix(self):
        cases = [
            ("https://api.siliconflow.cn/v1", "Qwen/Qwen3.5-35B-A3B",
             "sf_budget", ["off", "low", "medium", "high"]),
            ("https://api.siliconflow.cn/v1", "tencent/Hy4.1-flash",
             "sf_switch", ["off", "on"]),
            ("https://api.siliconflow.cn/v1", "deepseek-ai/DeepSeek-V4-Pro",
             "sf_v4", ["off", "medium", "high"]),
            ("https://api.siliconflow.cn/v1", "THUDM/GLM-Z1-9B-0414",
             "sf_budget_soft", ["off", "low", "medium", "high"]),
            ("https://api.deepseek.com/v1", "deepseek-reasoner",
             "ds_reasoner", ["low", "medium", "high"]),
            ("https://api.deepseek.com/v1", "deepseek-chat", "none", ["auto"]),
            ("https://open.bigmodel.cn/api/paas/v4", "glm-5.4",
             "zhipu_always", ["low", "medium", "high"]),
            ("https://api.openai.com/v1", "gpt-5.1",
             "openai_effort", ["off", "low", "medium", "high"]),
        ]
        for base, model, mode, levels in cases:
            with self.subTest(model=model):
                cap = ai_llm.thinking_capability(
                    {"base_url": base, "model": model, "thinking_level": "off"})
                self.assertEqual(cap["mode"], mode)
                self.assertEqual(cap["levels"], levels)
                self.assertEqual(len(cap["options"]), len(levels))
                self.assertIn(cap["level"], levels)

    def test_platform_specific_params(self):
        sf = "https://api.siliconflow.cn/v1"
        self.assertEqual(ai_llm._thinking_params(
            {"base_url": sf, "model": "Qwen/Qwen3.5-35B-A3B", "thinking_level": "high"}),
            {"enable_thinking": True, "thinking_budget": 2048})
        self.assertEqual(ai_llm._thinking_params(
            {"base_url": sf, "model": "deepseek-ai/DeepSeek-V4-Flash", "thinking_level": "high"}),
            {"enable_thinking": True, "reasoning_effort": "max"})
        self.assertEqual(ai_llm._thinking_params(
            {"base_url": sf, "model": "deepseek-ai/DeepSeek-V4-Flash", "thinking_level": "off"}),
            {"enable_thinking": False})
        self.assertEqual(ai_llm._thinking_params(
            {"base_url": "https://api.deepseek.com/v1",
             "model": "deepseek-reasoner", "thinking_level": "medium"}),
            {"reasoning_effort": "high"})
        self.assertEqual(ai_llm._thinking_params(
            {"base_url": "https://open.bigmodel.cn/api/paas/v4",
             "model": "glm-5.4", "thinking_level": "low"}),
            {"reasoning_effort": "low"})
        self.assertEqual(ai_llm._thinking_params(
            {"base_url": "https://api.openai.com/v1",
             "model": "gpt-5.1", "thinking_level": "off"}),
            {"reasoning_effort": "none"})

    def test_normalize_clamps_unsupported_level(self):
        # 从支持三档的 Qwen3 换到只有开关的 Hy4.1-flash，高档必须被收敛
        cfg = ai_llm.normalize_config({
            "base_url": "https://api.siliconflow.cn/v1",
            "model": "tencent/Hy4.1-flash", "thinking_level": "high"})
        self.assertEqual(cfg["thinking_level"], "off")
        # 常开思考的模型没有 off，收敛到第一档
        cfg = ai_llm.normalize_config({
            "base_url": "https://open.bigmodel.cn/api/paas/v4",
            "model": "glm-5.4", "thinking_level": "off"})
        self.assertEqual(cfg["thinking_level"], "low")


class TestUpdater(unittest.TestCase):
    def test_apply_zip_preserves_user_data(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            zp, app = tmp / "new.zip", tmp / "app"
            app.mkdir()
            with zipfile.ZipFile(zp, "w") as zf:
                zf.writestr("微博聊天.exe", "NEW_MAIN")
                zf.writestr("internal/updater.exe", "NEW_UPDATER")
                zf.writestr("internal/foo.dll", "DLL")
                zf.writestr("data/chat.db", "SHOULD_NOT_OVERWRITE")
                zf.writestr("cookies.dat", "SHOULD_NOT_OVERWRITE")
                zf.writestr("temp/updater.log", "SHOULD_NOT_OVERWRITE")
            for p, content in [("data/chat.db", "OLD_DB"), ("cookies.dat", "OLD_COOKIE"),
                               ("temp/updater.log", "OLD_LOG")]:
                f = app / p
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(content, encoding="utf-8")
            with open(tmp / "u.log", "w", encoding="utf-8") as fp:
                ok, _ = updater.apply_zip(zp, app, fp)
            self.assertTrue(ok)
            self.assertEqual((app / "微博聊天.exe").read_text(encoding="utf-8"), "NEW_MAIN")
            self.assertEqual((app / "internal" / "updater.exe").read_text(encoding="utf-8"),
                             "NEW_UPDATER")
            self.assertEqual((app / "data" / "chat.db").read_text(encoding="utf-8"), "OLD_DB")
            self.assertEqual((app / "cookies.dat").read_text(encoding="utf-8"), "OLD_COOKIE")
            self.assertEqual((app / "temp" / "updater.log").read_text(encoding="utf-8"), "OLD_LOG")
            self.assertEqual(updater.find_exe(app).name, "微博聊天.exe")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestFrontend(unittest.TestCase):
    HTML = (ROOT / "viewer" / "index.html").read_text(encoding="utf-8")

    @classmethod
    def setUpClass(cls):
        cls.node = shutil.which("node")
        if not cls.node:
            raise unittest.SkipTest("node 不可用，跳过前端函数测试")

    @staticmethod
    def _extract_fn(name):
        m = re.search(r"function " + name + r"\([^)]*\) \{.*?\n\}", TestFrontend.HTML, re.S)
        if not m:
            raise AssertionError(f"未找到函数 {name}")
        return m.group(0)

    def _run_js(self, code):
        tmp = Path(tempfile.mkdtemp())
        try:
            p = tmp / "t.js"
            p.write_text(code, encoding="utf-8")
            r = subprocess.run([self.node, str(p)], capture_output=True, text=True,
                               encoding="utf-8")
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout.strip()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_sys_category(self):
        cases = [
            ("@Ironman 是本轮最佳手气", "redpacket"),
            ("@张三 成为运气王", "redpacket"),
            ("收到红包消息，请在手机上查看", "redpacket"),
            ("@李四 领取了你的红包（红包已领完）", "redpacket"),
            ("@王五 撤回了一条消息", "recall"),
            ("谨防诈骗，请勿转账", "fraud"),
            ("恭喜 @赵六 升级至 LV6", "level"),
            ("获得早鸟标识", "badge"),
            ("@孙七 加入了群", "join"),
            ("我发布了新微博，快来围观", "newpost"),
            ("空降本群", "other"),
        ]
        js = (self._extract_fn("sysCategory") + "\nconst cases=" +
              json.dumps(cases, ensure_ascii=False) +
              ";\nfor (const [c, want] of cases) {"
              "const got = sysCategory({content: c, type: 1});"
              "if (got !== want) { console.error(c, '->', got, 'want', want); process.exit(1); }"
              "}\nconsole.log('OK');")
        self.assertEqual(self._run_js(js), "OK")

    def test_msg_meta_matches_python(self):
        js = ("let selfUid='100';\n"
              "function quoteOf(){return null;}\n"
              "function isLinkCardMsg(){return false;}\n" +
              self._extract_fn("msgMeta") + "\nconst cases=" +
              json.dumps(self.SAMPLES_CASES(), ensure_ascii=False) +
              ";\nconst out=cases.map(c=>msgMeta(c,'').special?1:0);"
              "console.log(JSON.stringify(out));")
        got = json.loads(self._run_js(js))
        want = [1 if e else 0 for _, _, _, _, e in TestSystemJudgement.SAMPLES]
        # 前端只接收 JSON 字符串或 null 的 extra；dict 样本不在传输形态内
        want = [w for w, (_, _, _, extra, _) in zip(want, TestSystemJudgement.SAMPLES)
                if not isinstance(extra, dict)]
        self.assertEqual(got, want)

    @staticmethod
    def SAMPLES_CASES():
        out = []
        for recall, typ, sid, extra, _ in TestSystemJudgement.SAMPLES:
            if isinstance(extra, dict):
                continue
            out.append({"recall": recall, "type": typ, "sender_id": sid, "extra": extra})
        return out

    def test_keep_chat_scroll_up(self):
        js = ("const box = { scrollTop: 0, scrollHeight: 1000, clientHeight: 400, "
              "children: [], getBoundingClientRect(){ return {top: 0}; } };\n"
              "const $ = id => id === 'msgs' ? box : null;\n"
              "function makeRows(){ return [0, 300, 700].map((t, i) => "
              "({offsetTop: t, height: [300, 400, 300][i], isConnected: true, "
              "getBoundingClientRect(){ return {top: this.offsetTop - box.scrollTop, "
              "bottom: this.offsetTop + this.height - box.scrollTop}; }})); }\n" +
              self._extract_fn("keepChatScrollUp") + "\n"
              "function growFirst(delta){ box.children[0].height += delta; "
              "for (let i=1;i<box.children.length;i++) box.children[i].offsetTop += delta; "
              "box.scrollHeight += delta; }\n"
              "box.children = makeRows(); box.scrollTop = 600;   // 贴底\n"
              "keepChatScrollUp(() => growFirst(50));\n"
              "if (box.scrollTop !== 1050) throw new Error('贴底未补到底: ' + box.scrollTop);\n"
              "box.children = makeRows(); box.scrollTop = 200;   // 翻历史\n"
              "keepChatScrollUp(() => growFirst(50));\n"
              "if (box.scrollTop !== 250) throw new Error('翻历史锚点漂移: ' + box.scrollTop);\n"
              "console.log('OK');")
        self.assertEqual(self._run_js(js), "OK")

    def test_ai_base_url_preset(self):
        n_presets = sum(1 for v in ai_llm.PROVIDERS.values() if v["base_url"])
        js = ("const document = {createElement(){return {value:'',textContent:''};}};\n"
              "const els = {"
              "aiBaseUrlPreset:{innerHTML:'',options:[],value:'',"
              "appendChild(o){this.options.push(o);}},"
              "aiBaseUrl:{value:'',focus(){this.focused=true;}}};\n"
              "const $ = id => els[id];\n"
              "function scheduleThinkingRefresh(){}\n" +
              self._extract_fn("fillAiBaseUrlPresets") + "\n" +
              self._extract_fn("onAiBaseUrlInput") + "\n" +
              self._extract_fn("onAiBaseUrlPreset") + "\n"
              "const providers=" + json.dumps(ai_llm.PROVIDERS, ensure_ascii=False) + ";\n"
              "fillAiBaseUrlPresets({providers});\n"
              "if (els.aiBaseUrlPreset.options.length !== " + str(n_presets + 1) +
              ") throw new Error('选项数量不对');\n"
              "onAiBaseUrlPreset({value:'https://api.siliconflow.cn/v1'});\n"
              "if (els.aiBaseUrl.value !== 'https://api.siliconflow.cn/v1') "
              "throw new Error('选择预设未填地址');\n"
              "if (els.aiBaseUrlPreset.value !== 'https://api.siliconflow.cn/v1') "
              "throw new Error('预设未高亮');\n"
              "els.aiBaseUrl.value = 'https://my.proxy/v1/'; onAiBaseUrlInput();\n"
              "if (els.aiBaseUrlPreset.value !== '__custom__') "
              "throw new Error('自定义地址未切到自定义');\n"
              "onAiBaseUrlPreset({value:'__custom__'});\n"
              "if (els.aiBaseUrl.value !== 'https://my.proxy/v1/') "
              "throw new Error('切自定义清空了地址');\n"
              "console.log('OK');")
        self.assertEqual(self._run_js(js), "OK")

    def test_thinking_options_render(self):
        js = ("const document = {createElement(){return {value:'',textContent:''};}};\n"
              "const els = {aiThinking:{options:[],value:'',"
              "set innerHTML(v){if(v==='')this.options=[];},"
              "appendChild(o){this.options.push(o);}},"
              "aiThinkingNote:{textContent:''}};\n"
              "const $ = id => els[id];\n" +
              self._extract_fn("renderThinkingOptions") + "\n" +
              "renderThinkingOptions({options:[{value:'off',label:'关闭'},"
              "{value:'low',label:'轻'},{value:'medium',label:'中'},"
              "{value:'high',label:'深'}],level:'medium',note:'Qwen3'});\n"
              "if (els.aiThinking.options.length !== 4 || els.aiThinking.value !== 'medium' "
              "|| els.aiThinkingNote.textContent !== 'Qwen3') throw new Error('四档渲染失败');\n"
              "renderThinkingOptions({options:[{value:'off',label:'关闭'},"
              "{value:'on',label:'开启'}],level:'off',note:'仅开关'});\n"
              "if (els.aiThinking.options.length !== 2 || els.aiThinking.value !== 'off') "
              "throw new Error('开关型渲染失败');\n"
              "console.log('OK');")
        self.assertEqual(self._run_js(js), "OK")

    def test_inline_scripts_syntax(self):
        blocks = re.findall(r"<script[^>]*>(.*?)</script>", self.HTML, re.S)
        self.assertTrue(blocks)
        tmp = Path(tempfile.mkdtemp())
        try:
            for i, b in enumerate(blocks):
                p = tmp / f"b{i}.js"
                p.write_text(b, encoding="utf-8")
                r = subprocess.run([self.node, "--check", str(p)],
                                   capture_output=True, text=True, encoding="utf-8")
                self.assertEqual(r.returncode, 0, f"script #{i}: {r.stderr}")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestSyncPaging(unittest.TestCase):
    """翻页大小与各保险丝的条数口径一致。"""

    def test_page_size_and_fuses(self):
        import asyncio
        from unittest import mock
        import serve
        import sync

        self.assertEqual(sync.PAGE_SIZE, 50)
        self.assertEqual(sync.MAX_PAGES_PER_GROUP * sync.PAGE_SIZE, 2000)
        self.assertEqual(serve.RECENT_MAX_PAGES * sync.PAGE_SIZE, 1000)
        self.assertEqual(serve.HISTORY_MAX_PAGES * sync.PAGE_SIZE, 100000)

        urls = []

        async def fake_fetch(backend, url):
            urls.append(url)
            return {"messages": [], "direct_messages": []}

        with mock.patch.object(sync, "fetch_json", fake_fetch), \
             mock.patch.object(sync, "touch_sync"):
            conn = sqlite3.connect(":memory:")
            asyncio.run(sync.sync_group(None, conn, "123", "群"))
            asyncio.run(sync.sync_dm(None, conn, "456", "私聊"))
            conn.close()
        self.assertEqual(len(urls), 2)
        for u in urls:
            self.assertIn("count=50", u)


class TestAgentPromptLayers(unittest.TestCase):
    """流程层放松：常驻提示词只留底线，日报格式按需注入，工具只讲能力不规定步骤。"""

    def test_system_prompt_is_short_and_script_free(self):
        import ai_agent
        p = ai_agent.SYSTEM_PROMPT
        self.assertLess(len(p), 700)
        for phrase in ("<日报>", "必须调用", "必须先", "仅当用户", "改用 summarize_range",
                       "offset=已读条数", "逐条读取预算"):
            self.assertNotIn(phrase, p)

    def test_report_hint_injected_on_demand(self):
        from unittest import mock
        import ai_agent
        with mock.patch.object(ai_agent, "_context_prompt", return_value="CTX"):
            plain = ai_agent._system_prompt_for("这个群上周聊了什么？", None, "g1")
            daily = ai_agent._system_prompt_for("生成 2026-01-01 群聊日报", None, "g1")
        self.assertNotIn("<日报>", plain)
        self.assertIn("CTX", plain)
        self.assertIn(ai_agent.REPORT_HINT.strip(), daily)
        self.assertIn("话题：", daily)

    def test_tool_defs_describe_capability_not_workflow(self):
        import ai_tools
        descs = " ".join(t["function"]["description"] for t in ai_tools.TOOL_DEFS)
        for phrase in ("仅用于", "必须继续调用", "不能只报条数", "改用 summarize_range",
                       "不要自行编造编号"):
            self.assertNotIn(phrase, descs)
        names = {t["function"]["name"] for t in ai_tools.TOOL_DEFS}
        self.assertEqual(names, {
            "query_messages", "summarize_range", "search_messages", "message_stats",
            "list_conversations", "list_members", "get_context", "media_stats"})

    def test_tool_notes_drop_workflow_script(self):
        import ai_tools
        for fn, phrase in ((ai_tools._stats_query, "必须调用 summarize_range"),
                           (ai_tools._summarize_range, "须按话题用卡片格式输出")):
            consts = [c for c in fn.__code__.co_consts if isinstance(c, str)]
            self.assertFalse(any(phrase in c for c in consts), f"{fn.__name__} 仍含 {phrase}")


class TestAiToolset(unittest.TestCase):
    """只读工具集：白名单参数化查询、统计维度、目录、上下文与媒体分布。"""

    def setUp(self):
        from unittest import mock
        import ai_tools
        import store
        self.ai_tools = ai_tools
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE groups (group_id TEXT PRIMARY KEY, name TEXT, member_count INTEGER,
                                 last_msg_at REAL, kind TEXT DEFAULT 'group');
            CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, group_id TEXT,
                msg_key TEXT, sender TEXT, sender_id TEXT, content TEXT, time_str TEXT,
                sort_ts REAL, extra TEXT, type INTEGER, media_type INTEGER,
                sub_type INTEGER, recall INTEGER DEFAULT 0);
            CREATE TABLE users (uid TEXT PRIMARY KEY, screen_name TEXT, remark TEXT);
            CREATE TABLE group_members (gid TEXT, uid TEXT, nick TEXT);
        """)
        self.conn.executemany("INSERT INTO groups VALUES (?,?,?,?,?)", [
            ("g1", "测试群", 5, 1767225600, "group"),
            ("g2", "私聊小王", None, 1767145600, "user"),
        ])
        self.conn.executemany("INSERT INTO users VALUES (?,?,?)", [
            ("u1", "张三", "老张"), ("u2", "李四", None),
        ])
        self.conn.executemany("INSERT INTO group_members VALUES (?,?,?)", [
            ("g1", "u1", "阿三"), ("g1", "u2", "小四"),
        ])
        msgs = [
            ("g1", "100", "u1", "2025-12-01 10:00", None, "早上的文字", 0),
            ("g1", "101", "u1", "2025-12-01 10:05", 1, "分享图片", 0),
            ("g1", "102", "u2", "2026-01-01 14:20", 0, "看 https://t.cn/abc", 0),
            ("g1", "103", "u1", "2026-01-01 14:21", 10, "视频", 0),
            ("g1", "104", "u2", "2026-01-01 15:00", 5, "文件", 0),
            ("g1", "105", None, "2026-01-01 15:01", None, "李四加入了群聊", 100),
            ("g2", "200", "u1", "2026-01-02 09:00", None, "私聊内容", 0),
        ]
        self.conn.executemany(
            "INSERT INTO messages (group_id, msg_key, sender_id, time_str, media_type, content, type) "
            "VALUES (?,?,?,?,?,?,?)",
            [(g, mid, uid, ts, mt, txt, typ) for g, mid, uid, ts, mt, txt, typ in msgs])
        self.conn.commit()
        self.patch = mock.patch.object(store, "display_name_sql",
                                       return_value="COALESCE(gm.nick, u.screen_name, m.sender_id, '未知成员')")
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.conn.close()

    def _run(self, name, args, collector=None):
        cfg = {"max_messages_per_ask": 100}
        col = collector or self.ai_tools.EvidenceCollector()
        return self.ai_tools.run_tool(self.conn, name, args, col, cfg), col

    def test_whitelist_schemas_valid(self):
        for t in self.ai_tools.TOOL_DEFS:
            self.assertEqual(t["type"], "function")
            fn = t["function"]
            self.assertEqual(fn["parameters"]["type"], "object")
            self.assertIsInstance(fn["parameters"]["properties"], dict)

    def test_stats_month_sender_and_time_order(self):
        out, _ = self._run("message_stats", {
            "group_id": "g1", "by": "month", "order": "time_asc"})
        self.assertIn("2025-12：2 条", out)
        self.assertIn("2026-01：3 条", out)
        self.assertLess(out.index("2025-12：2 条"), out.index("2026-01：3 条"))
        out, _ = self._run("message_stats", {
            "group_id": "g1", "by": "sender", "sender_id": "u1"})
        self.assertIn("共 3 条", out)
        self.assertNotIn("小四", out)
        for dim in ("day", "hour", "weekday", "group"):
            out, _ = self._run("message_stats", {"by": dim})
            self.assertIn("非系统消息共 6 条", out)

    def test_list_conversations_and_members(self):
        out, _ = self._run("list_conversations", {"keyword": "测试"})
        self.assertIn("g1 | 测试群", out)
        self.assertNotIn("g2 |", out)
        out, _ = self._run("list_conversations", {"kind": "user"})
        self.assertIn("单聊", out)
        self.assertIn("g2", out)
        out, _ = self._run("list_members", {"group_id": "g1"})
        self.assertIn("uid=u1 | 阿三", out)
        self.assertIn("uid=u2 | 小四", out)
        self.assertIn("发言 3 条", out)
        out, _ = self._run("list_members", {"group_id": "g1", "keyword": "老张"})
        self.assertIn("阿三", out)
        self.assertNotIn("小四", out)

    def test_get_context_anchors_and_registers_citations(self):
        out, col = self._run("get_context", {"group_id": "g1", "mid": "102", "around": 2})
        self.assertIn("锚点 mid=102", out)
        self.assertEqual([c["mid"] for c in col.citations], ["100", "101", "102", "103", "104"])
        out2, _ = self._run("get_context", {"group_id": "g1", "time_str": "2026-01-01 14:21"})
        self.assertIn("锚点 mid=103", out2)
        with self.assertRaises(self.ai_tools.ToolError):
            self._run("get_context", {"group_id": "g1"})

    def test_media_stats_without_local_paths(self):
        out, _ = self._run("media_stats", {"group_id": "g1"})
        self.assertIn("图片：1 条", out)
        self.assertIn("视频：1 条", out)
        self.assertIn("文件：1 条", out)
        self.assertIn("含链接的消息", out)
        self.assertNotIn("path", out.lower())

    def test_summarize_lets_model_pick_representatives(self):
        from unittest import mock
        calls = []

        def fake_chat(cfg, messages, **kwargs):
            calls.append(messages[-1]["content"])
            return {"content": "决定下周上线 ⟨3⟩；另有图片 ⟨2⟩ 与无效 ⟨999⟩"}

        col = self.ai_tools.EvidenceCollector()
        with mock.patch.object(self.ai_tools.ai_llm, "chat_once", fake_chat):
            out = self.ai_tools.run_tool(
                self.conn, "summarize_range", {"group_id": "g1"}, col, {})
        self.assertEqual(len(calls), 1)  # 没有额外的选消息请求
        self.assertIn("⟨3⟩", calls[0])    # 原文带段内标记发给模型
        self.assertEqual([c["mid"] for c in col.citations], ["102", "101"])
        self.assertIn("决定下周上线 [1]", out)
        self.assertIn("另有图片 [2]", out)
        self.assertNotIn("⟨", out)

    def test_summarize_fallback_when_model_gives_no_marks(self):
        from unittest import mock
        col = self.ai_tools.EvidenceCollector()
        with mock.patch.object(self.ai_tools.ai_llm, "chat_once",
                               return_value={"content": "无标记摘要"}):
            out = self.ai_tools.run_tool(
                self.conn, "summarize_range", {"group_id": "g1"}, col, {})
        self.assertGreaterEqual(len(col.citations), 1)
        self.assertIn("可点击引用的真实消息", out)

    def test_unknown_tool_rejected(self):
        with self.assertRaises(self.ai_tools.ToolError):
            self._run("DROP TABLE messages", {})


class TestLoginExpiredSignal(unittest.TestCase):
    """登录失效自动弹扫码：信号幂等、复位与 OG 误判防护。"""

    def test_notify_is_idempotent_and_resets_after_relogin(self):
        import serve
        from unittest import mock

        serve.reset_login_expired()
        broadcasts = []
        try:
            with mock.patch.object(serve.HUB, "broadcast",
                                   side_effect=lambda kind, **kw: broadcasts.append(kind)), \
                 mock.patch.object(serve.SYNC, "cancel"), \
                 mock.patch.object(serve, "_stop_realtime"):
                self.assertTrue(serve.notify_login_expired("Auth failed"))
                self.assertFalse(serve.notify_login_expired("Auth failed again"))
                self.assertEqual(broadcasts, ["login_expired"])
                self.assertTrue(serve.login_expired())
                serve.reset_login_expired()
                self.assertFalse(serve.login_expired())
                self.assertTrue(serve.notify_login_expired("第二次失效"))
                self.assertEqual(broadcasts, ["login_expired", "login_expired"])
        finally:
            serve.reset_login_expired()

    def test_lp_auth_failed_only_on_explicit_auth_errors(self):
        import serve

        class Resp:
            def __init__(self, status_code=200, url="", text=""):
                self.status_code = status_code
                self.url = url
                self.text = text

        bad = [
            Resp(401),
            Resp(403),
            Resp(200, "https://passport.weibo.com/visitor/genvisitor"),
            Resp(200, "https://weibo.com/ajax/statuses/show",
                 '{"ok": false, "error": "Auth failed, Cookie expires or invalid."}'),
        ]
        good = [
            Resp(200, "https://mp.weixin.qq.com/s/xxx", "<html>微信文章</html>"),
            Resp(500, "https://weibo.com/ajax/statuses/show", "upstream error"),
            Resp(200, "https://weibo.com/ajax/statuses/show", '{"ok": 1, "text_raw": "正文"}'),
        ]
        for r in bad:
            with self.subTest(bad=r.status_code):
                self.assertTrue(serve._lp_auth_failed(r))
        for r in good:
            with self.subTest(good=r.status_code):
                self.assertFalse(serve._lp_auth_failed(r))

    def test_frontend_handles_login_expired_once(self):
        html = (ROOT / "viewer" / "index.html").read_text(encoding="utf-8")
        self.assertIn("d.kind === 'login_expired'", html)
        self.assertIn("d.kind === 'logout'", html)
        self.assertIn("if (!loggedIn) return;", html)


class TestSyntax(unittest.TestCase):
    def test_all_py_parse(self):
        for p in ROOT.glob("*.py"):
            with self.subTest(file=p.name):
                ast.parse(p.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
