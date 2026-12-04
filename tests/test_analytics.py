"""第一梯队功能护栏：#7 Traces 搜索过滤 + #2 工具用量统计。

遵循项目惯例：字符串断言钉死关键接线点（VIEWS/TITLES 对齐由
test_zero_cost_audit 覆盖），行为断言走纯 Python 模块，不起 HTTP 服务。
"""
from __future__ import annotations

import unittest
from pathlib import Path

from backend import api, db, toolstats, traces

ROOT = Path(__file__).resolve().parent.parent


class _AnalyticsDataTest(unittest.TestCase):
    def setUp(self):
        db.init_db()   # 跑 MIGRATIONS，补上 executions.steps 等后加的列
        pid = "proj-analytic-test"
        tid = "task-analytic-1"
        db.x("INSERT OR REPLACE INTO projects(id,name,goal,targets,status,mode,roe,created_at,updated_at) "
             "VALUES(?,?,?,?,?,?,?,?,?)",
             (pid, "t", "g", "[]", "Draft", "pending", "", db.now(), db.now()))
        db.x("INSERT OR REPLACE INTO tasks(id,project_id,title,capability,status,created_at,updated_at) "
             "VALUES(?,?,?,?,?,?,?)", (tid, pid, "SQL 注入探测", "native", "Completed", db.now(), db.now()))
        db.x("INSERT OR REPLACE INTO executions(id,project_id,task_id,agent_id,status,steps,started_at) "
             "VALUES(?,?,?,?,?,?,?)",
             ("exec-1", pid, tid, "agent-x", "Succeeded",
              db.jdumps([
                  {"i": 1, "t": "tool", "name": "Bash", "input": "curl -i /?id=1'"},
                  {"i": 2, "t": "text", "text": "发现 SQL 注入漏洞，参数 id 存在报错回显"},
              ]), db.now()))


class TestTracesSearchParam(_AnalyticsDataTest):
    def test_list_endpoint_accepts_q(self):
        """api_traces_list 必须把 q= 转给全文检索，而不是忽略。"""
        src = (ROOT / "backend" / "api.py").read_text(encoding="utf-8")
        self.assertIn('@route("GET", r"/api/traces/list")', src)
        self.assertIn('ctx.query.get("q")', src)
        # 必须真的转调 search，不能只解个参数就丢掉
        self.assertIn("traces.search(project_id, q", src)

    def test_search_matches_agent_and_tool(self):
        pid = "proj-analytic-test"
        hits = traces.search(pid, "Bash")
        self.assertTrue(any(h["execution_id"] == "exec-1" for h in hits), hits)
        # 中文 2-gram：文本里的「注入探测」应能被「注入」命中
        hits2 = traces.search(pid, "注入")
        self.assertTrue(any(h["execution_id"] == "exec-1" for h in hits2), hits2)


class TestToolStats(_AnalyticsDataTest):
    def test_aggregate_counts_tool_steps(self):
        r = toolstats.aggregate("proj-analytic-test")
        names = {t["name"]: t["calls"] for t in r["tools"]}
        self.assertGreaterEqual(names.get("Bash", 0), 1)
        self.assertEqual(r["fields"]["avg_ms"].startswith("恒为 null"), True)

    def test_no_fabricated_success_rate(self):
        """steps 没有统一成败标记时，fail_rate 必须是 None 而不是 0。"""
        r = toolstats.aggregate("proj-analytic-test")
        for tool in r["tools"]:
            if tool["fail_samples"] == 0:
                self.assertIsNone(tool["fail_rate"], tool)

    def test_route_registered(self):
        src = (ROOT / "backend" / "api.py").read_text(encoding="utf-8")
        self.assertIn('@route("GET", r"/api/stats/tools")', src)
        self.assertIn("toolstats.aggregate", src)


class TestAnalyticsFrontend(unittest.TestCase):
    def test_views_and_titles_registered(self):
        import re as _re
        boot = (ROOT / "frontend" / "app-boot.js").read_text(encoding="utf-8")
        core = (ROOT / "frontend" / "app-core.js").read_text(encoding="utf-8")
        self.assertIn("traces: renderTraces", boot)
        self.assertIn("stats: renderToolStats", boot)
        self.assertIn('traces: ["检索"', core)
        self.assertIn('stats: ["统计"', core)

    def test_nav_entries_present(self):
        html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
        self.assertIn('href="#/traces"', html)
        self.assertIn('href="#/stats"', html)
        self.assertIn('src="/app-analytics.js"', html)

    def test_analytics_uses_unified_api(self):
        js = (ROOT / "frontend" / "app-analytics.js").read_text(encoding="utf-8")
        self.assertIn("api(`/api/traces/list", js)
        self.assertIn("api(`/api/stats/tools", js)
        # 不能绕过统一包装直接 fetch
        self.assertNotIn("fetch(\"/api", js)

    def test_trace_detail_uses_correct_action(self):
        """查看执行详情必须走 /api/traces/{id}，不能误用 viewJson（会 404 not found）。"""
        js = (ROOT / "frontend" / "app-analytics.js").read_text(encoding="utf-8")
        self.assertIn("actAttr(\"viewTrace\"", js)
        self.assertIn("api(`/api/traces/${encodeURIComponent(eid)}`)", js)
        self.assertIn("function viewTrace", js)
        core = (ROOT / "frontend" / "app-core.js").read_text(encoding="utf-8")
        self.assertIn("viewTrace,", core)

    def test_get_trace_steps_always_list(self):
        """steps 为空时必须是 [] 而不是 {}（jloads 默认返回空 dict）。"""
        pid, tid = "proj-trace-empty", "task-trace-empty"
        db.init_db()
        db.x("INSERT OR REPLACE INTO tasks(id,project_id,title,capability,status,created_at,updated_at) "
             "VALUES(?,?,?,?,?,?,?)", (tid, pid, "t", "native", "Completed", db.now(), db.now()))
        db.x("INSERT OR REPLACE INTO executions(id,project_id,task_id,agent_id,status,steps,output,started_at) "
             "VALUES(?,?,?,?,?,?,?,?)", ("ex-empty", pid, tid, "a", "Succeeded", None, "some output", db.now()))
        t = traces.get_trace("ex-empty")
        self.assertEqual(t["steps"], [])
        self.assertIsInstance(t["steps"], list)

    def test_view_trace_falls_back_to_output(self):
        """合并后：无 steps 时弹窗内的 traceStepHtml 降级显示 output 正文。"""
        js = (ROOT / "frontend" / "app-analytics.js").read_text(encoding="utf-8")
        self.assertIn("function traceStepHtml", js)
        self.assertIn("Array.isArray(t.steps) ? t.steps : []", js)
        self.assertIn("没有结构化步骤记录", js)
        self.assertIn("t.output || \"(无产出)\"", js)


if __name__ == "__main__":
    unittest.main()
