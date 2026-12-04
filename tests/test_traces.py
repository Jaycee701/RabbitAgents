"""执行过程检索（traces）：跨 worker 复用观察，消除重复劳动。

守的是三条边界：
1. 检索只在**同项目**内 —— 过程内容可能含目标响应片段，不跨项目暴露；
2. 自动**排除调用方自己的任务** —— 每个 Agent 仍只做自己领到的活；
3. 命中片段要截断 —— 上下文紧凑，不能把整个执行记录灌进去。
"""
from __future__ import annotations

import unittest
from pathlib import Path

from backend import db, traces

ROOT = Path(__file__).resolve().parent.parent


class TestTokens(unittest.TestCase):
    def test_english_words(self):
        toks = traces._tokens("SQL injection error")
        self.assertIn("sql", toks)
        self.assertIn("injection", toks)

    def test_cjk_bigrams(self):
        toks = traces._tokens("数据库连接失败")
        self.assertIn("数据", toks)
        self.assertIn("库连", toks)

    def test_stopwords_removed(self):
        toks = traces._tokens("the and for")
        self.assertEqual(toks, [])

    def test_empty_query(self):
        self.assertEqual(traces._tokens("  "), [])


class TestFlattenRanked(unittest.TestCase):
    """展平逻辑（原 _flatten）现在分层：语义进 primary，工具输出进 secondary。"""

    def _split(self, obj):
        primary: list[str] = []
        secondary: list[str] = []
        traces._flatten_ranked(obj, primary, secondary)
        return primary, secondary

    def test_nested_dict_and_list(self):
        primary, _ = self._split(
            {"tool": "Bash", "args": {"cmd": "nmap -sV"}, "result": ["open", "22/tcp"]}
        )
        joined = " ".join(primary)
        self.assertIn("Bash", joined)
        self.assertIn("nmap -sV", joined)
        self.assertIn("22/tcp", joined)

    def test_depth_limit(self):
        """太深的嵌套要停止下钻，不能无限递归。"""
        deep: object = "leaf"
        for _ in range(20):
            deep = {"a": deep}
        primary, _ = self._split(deep)
        self.assertNotIn("leaf", primary)
        self.assertTrue(primary, "浅层键名仍应保留（工具名靠它命中）")

    def test_none_safe(self):
        primary, secondary = self._split(None)
        self.assertEqual(primary, [])
        self.assertEqual(secondary, [])

    def test_result_subtree_goes_to_secondary(self):
        """t=result 的工具输出进 secondary，不能污染语义层。"""
        primary, secondary = self._split([
            {"t": "tool", "name": "Bash", "input": "ls -l"},
            {"t": "result", "text": "drwxr-xr-x 1 u g 0 Nov 17 lane3_review"},
        ])
        self.assertTrue(any("ls -l" in x for x in primary))
        self.assertTrue(any("drwxr-xr-x" in x for x in secondary))
        self.assertFalse(any("drwxr-xr-x" in x for x in primary))


class TestMatch(unittest.TestCase):
    def test_any_token_matches(self):
        """多词查询用 OR —— 只要命中一个词元就算相关线索。"""
        texts = ["执行 nmap 扫描，22 端口开放"]
        ok, snippet = traces._match(texts, ["sql", "nmap"])
        self.assertTrue(ok)
        self.assertIn("nmap", snippet)

    def test_no_match(self):
        ok, snippet = traces._match(["hello world"], ["sql", "注入"])
        self.assertFalse(ok)
        self.assertEqual(snippet, "")

    def test_snippet_truncated(self):
        long_text = "x" * 5000 + "needle" + "y" * 5000
        ok, snippet = traces._match([long_text], ["needle"])
        self.assertTrue(ok)
        self.assertLessEqual(len(snippet), traces._MAX_SNIPPET + 1)


class TestSearchScope(unittest.TestCase):
    """范围隔离是最关键的边界。"""

    def setUp(self):
        db.init_db()
        self.pid = "pj_traces_test"
        self.other = "pj_traces_other"
        for pid in (self.pid, self.other):
            if db.q1("SELECT id FROM projects WHERE id=?", (pid,)):
                db.x("DELETE FROM tasks WHERE project_id=?", (pid,))
                db.x("DELETE FROM executions WHERE project_id=?", (pid,))
                db.x("DELETE FROM projects WHERE id=?", (pid,))
            db.x(
                "INSERT INTO projects(id,name,goal,targets,status,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (pid, "T", "g", "[]", "Draft", db.now(), db.now()),
            )

    def tearDown(self):
        for pid in (self.pid, self.other):
            db.x("DELETE FROM executions WHERE project_id=?", (pid,))
            db.x("DELETE FROM tasks WHERE project_id=?", (pid,))
            db.x("DELETE FROM projects WHERE id=?", (pid,))

    def _mk(self, pid: str, tid: str, output: str, steps=None, status="Succeeded"):
        db.x(
            "INSERT INTO tasks(id,project_id,title,capability,status,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (tid, pid, "任务" + tid, "http_probe", "Completed", db.now(), db.now()),
        )
        db.x(
            "INSERT INTO executions(id,task_id,project_id,agent_id,attempt,status,started_at,"
            "finished_at,latency_ms,output,error,meta,steps) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("ex_" + tid, tid, pid, "ag_x", 1, status, db.now(), db.now(), 5,
             output, "", "{}", db.jdumps(steps or {})),
        )

    def test_finds_in_same_project(self):
        self._mk(self.pid, "tk_a", "发现 SQL 语法错误：You have an error in your SQL syntax")
        hits = traces.search(self.pid, "SQL 语法错误")
        self.assertTrue(hits)
        self.assertEqual(hits[0]["task_id"], "tk_a")

    def test_excludes_other_project(self):
        """跨项目不暴露 —— 过程内容可能含目标响应片段。"""
        self._mk(self.other, "tk_b", "发现 SQL 语法错误")
        hits = traces.search(self.pid, "SQL 语法错误")
        self.assertEqual(hits, [])

    def test_excludes_own_task(self):
        """自动排除调用方自己的任务，避免自己检索自己。"""
        self._mk(self.pid, "tk_c", "发现 SQL 语法错误")
        hits = traces.search(self.pid, "SQL 语法错误", exclude_task_id="tk_c")
        self.assertEqual(hits, [])

    def test_searches_steps_not_only_output(self):
        """真正的价值在执行过程里 —— 最终输出没写，过程里写了。"""
        self._mk(
            self.pid,
            "tk_d",
            "（无输出）",
            steps=[{"i": 1, "tool": "Bash", "cmd": "curl -v http://x/api?id=1'"}],
        )
        hits = traces.search(self.pid, "curl")
        self.assertTrue(hits, "执行过程里的内容应可被检索到")
        self.assertIn("curl", hits[0]["snippet"])

    def test_tool_name_searchable(self):
        """按工具名找很常见（找谁跑过 nmap）。"""
        self._mk(self.pid, "tk_e", "", steps=[{"tool": "nmap", "args": ["-sV"]}])
        hits = traces.search(self.pid, "nmap")
        self.assertTrue(hits)

    def test_empty_query_returns_nothing(self):
        self._mk(self.pid, "tk_f", "任意内容")
        self.assertEqual(traces.search(self.pid, ""), [])
        self.assertEqual(traces.search("", "x"), [])

    def test_failed_execution_also_searchable(self):
        """失败执行的过程也可能有线索（如报错信息）。"""
        self._mk(self.pid, "tk_g", "connection refused", status="Failed")
        hits = traces.search(self.pid, "connection refused")
        self.assertTrue(hits)


class TestListAndGet(unittest.TestCase):
    def setUp(self):
        db.init_db()
        self.pid = "pj_traces_lg"
        if db.q1("SELECT id FROM projects WHERE id=?", (self.pid,)):
            db.x("DELETE FROM executions WHERE project_id=?", (self.pid,))
            db.x("DELETE FROM tasks WHERE project_id=?", (self.pid,))
            db.x("DELETE FROM projects WHERE id=?", (self.pid,))
        db.x(
            "INSERT INTO projects(id,name,goal,targets,status,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (self.pid, "T", "g", "[]", "Draft", db.now(), db.now()),
        )

    def tearDown(self):
        db.x("DELETE FROM executions WHERE project_id=?", (self.pid,))
        db.x("DELETE FROM tasks WHERE project_id=?", (self.pid,))
        db.x("DELETE FROM projects WHERE id=?", (self.pid,))

    def test_list_traces(self):
        db.x(
            "INSERT INTO tasks(id,project_id,title,capability,status,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            ("tk_lg", self.pid, "扫描", "port_scan", "Completed", db.now(), db.now()),
        )
        db.x(
            "INSERT INTO executions(id,task_id,project_id,agent_id,attempt,status,started_at,"
            "finished_at,latency_ms,output,error,meta,steps) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("ex_lg", "tk_lg", self.pid, "ag_x", 1, "Succeeded", db.now(), db.now(), 12,
             "out", "", "{}", "{}"),
        )
        items = traces.list_traces(self.pid)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["task_id"], "tk_lg")

    def test_get_trace_returns_full(self):
        db.x(
            "INSERT INTO tasks(id,project_id,title,capability,status,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            ("tk_gt", self.pid, "扫描", "port_scan", "Completed", db.now(), db.now()),
        )
        db.x(
            "INSERT INTO executions(id,task_id,project_id,agent_id,attempt,status,started_at,"
            "finished_at,latency_ms,output,error,meta,steps) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("ex_gt", "tk_gt", self.pid, "ag_x", 1, "Succeeded", db.now(), db.now(), 12,
             "out", "", "{}", db.jdumps([{"tool": "nmap"}])),
        )
        got = traces.get_trace("ex_gt")
        self.assertIsNotNone(got)
        self.assertEqual(got["steps"], [{"tool": "nmap"}])

    def test_get_missing_returns_none(self):
        self.assertIsNone(traces.get_trace("ex_nope"))


class TestSearchQuality(unittest.TestCase):
    """检索质量：Agent 语义优先于工具原始输出，片段按行落在命中处。

    背景：用户搜「认证/业务/API 复核」，四条结果全是一模一样的
    `drwxr-xr-x ... lane3_review` 目录列表 —— 因为旧实现把 steps 里
    t="result" 的工具输出和 Agent 自己的话混在一起搜，撞上文件名就返回
    整段 ls。原话：「那为什么都是这种形式呢」。
    """

    def _row(self):
        return {
            "steps": db.jdumps([
                {"i": 1, "t": "tool", "name": "Bash", "input": '{"command": "cat lane3_review/INDEX.md"}'},
                {"i": 2, "t": "result", "text": "drwxr-xr-x 1 21977 197609 0 Nov 17 12:17 hcp_evidence\n"
                                               "drwxr-xr-x 1 21977 197609 0 Nov 17 12:26 lane3_review"},
                {"i": 3, "t": "text", "text": "第 2 路（认证与授权）复核结论：越权与 IDOR 证据已确认。"},
            ]),
            "output": "结论：认证面存在越权。",
        }

    def test_step_texts_are_split_by_value(self):
        primary, secondary = traces._step_texts(self._row())
        self.assertTrue(any("复核结论" in p for p in primary), "Agent 正文应进 primary")
        self.assertTrue(any("cat lane3_review" in p for p in primary), "工具参数应进 primary")
        self.assertTrue(any("drwxr-xr-x" in s for s in secondary), "工具输出应进 secondary")
        self.assertFalse(any("drwxr-xr-x" in p for p in primary), "ls 输出不该混进 primary")

    def test_search_prefers_semantic_over_noise(self):
        primary, secondary = traces._step_texts(self._row())
        ok, snippet = traces._match(primary, ["复核"])
        self.assertTrue(ok)
        self.assertIn("复核结论", snippet)
        self.assertNotIn("drwxr-xr-x", snippet)

    def test_ls_line_scores_lower(self):
        """同样命中，正文行的质量分要高于 ls 权限行。"""
        text_ok = "前面一行\n认证复核已完成\n后面一行"
        text_ls = "drwxr-xr-x 1 u g 0 Nov 17 12:00 认证_复核\n第二行"
        _, q_ok = traces._snippet_at(text_ok, text_ok.find("复核"), 2)
        _, q_ls = traces._snippet_at(text_ls, text_ls.find("复核"), 2)
        self.assertGreater(q_ok, q_ls)

    def test_snippet_includes_context_lines(self):
        text = "第一行\n第二行\n命中关键词 在这里\n第四行\n第五行"
        snip, _ = traces._snippet_at(text, text.find("关键词"), 3, ctx_lines=1)
        self.assertIn("命中关键词", snip)
        self.assertIn("第二行", snip, "应带上一行上下文")
        self.assertIn("第四行", snip, "应带上一行下文")

    def test_search_falls_back_to_output(self):
        """语义层无命中时才回退工具输出，不能直接搜不到。"""
        row = {"steps": db.jdumps([{"i": 1, "t": "result", "text": "Server: Apache/2.4.6"}]), "output": ""}
        primary, secondary = traces._step_texts(row)
        ok, _ = traces._match(primary, ["apache"])
        self.assertFalse(ok, "primary 里没有")
        ok2, snip = traces._match(secondary, ["apache"])
        self.assertTrue(ok2, "secondary 兜底应命中")
        self.assertIn("Apache", snip)


class TestNoiseHandlingConsistency(unittest.TestCase):
    """ls 噪音治理要前后端口径一致：后端搜索分层 + 前端展示折叠。"""

    def test_backend_has_ls_detection(self):
        src = (ROOT / "backend" / "traces.py").read_text(encoding="utf-8")
        self.assertIn("_LS_LINE", src)
        self.assertIn("secondary", src)
        self.assertNotIn("def _flatten(obj", src)   # 旧的不分层版本已删

    def test_frontend_collapses_listing(self):
        core = (ROOT / "frontend" / "app-core.js").read_text(encoding="utf-8")
        css = (ROOT / "frontend" / "style.css").read_text(encoding="utf-8")
        self.assertIn("LS_PERM_LINE", core)
        self.assertIn("function looksLikeListing", core)
        self.assertIn("function stepBodyHtml", core)
        self.assertIn("已折叠", core)
        self.assertIn("还有 ${lines.length - maxLines} 行", core)
        self.assertIn(".step-listing", css)
        self.assertIn(".step-pre", css)

    def test_frontend_hides_noisy_snippet(self):
        """即使后端漏出纯 ls 片段，前端也不能把它当"命中"展示。"""
        analytics = (ROOT / "frontend" / "app-analytics.js").read_text(encoding="utf-8")
        self.assertIn("looksLikeListing", analytics)
        self.assertIn("原始输出已隐藏", analytics)

    def test_both_renderers_use_shared_helper(self):
        """工作流详情和执行详情都必须走同一个 helper，别再各写一套 <pre>。"""
        ops = (ROOT / "frontend" / "app-ops.js").read_text(encoding="utf-8")
        analytics = (ROOT / "frontend" / "app-analytics.js").read_text(encoding="utf-8")
        self.assertIn("stepBodyHtml(s.input", ops)
        self.assertIn("stepBodyHtml(s.text", ops)
        self.assertIn("stepBodyHtml(s.input || s.text", analytics)


if __name__ == "__main__":
    unittest.main()
