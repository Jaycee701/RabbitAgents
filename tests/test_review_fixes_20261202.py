"""2026-12-02 评审修复的回归护栏。

覆盖本轮修复的关键行为：
- launch TOCTOU：并发启动只允许一批任务（条件 UPDATE 原子抢占）
- dag：环输入不崩；Draft 不占 ready 名额
- memory.retrieve：扫描上限（不再全量 500 行分词）
- mcp.add_server：解释器代码执行参数拒绝；stdio env 最小集
- api：findings/pending 的 limit 校验（非法 400 而非 500）
- webhook token 不再接受查询串
"""
from __future__ import annotations

import json
import socket
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from backend import api, config, db, dag as dagmod, memory, mcp
from backend.master import replanner
from tests import _api_helpers as api_h

_BASE = ""
_SERVER = None
_OWNED = False


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _PlanHandler(BaseHTTPRequestHandler):
    """假主 Agent：每次 POST 计一次数，按脚本返回计划。"""

    calls = 0
    script: dict = {"reply": ""}

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        _PlanHandler.calls += 1
        payload = json.dumps(
            {"ok": True, "output": _PlanHandler.script.get("reply", "")},
            ensure_ascii=False,
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):  # noqa: N802
        return


PLAN_TEXT = "```json\n" + json.dumps(
    {"summary": "两步", "steps": [
        {"key": "s1", "title": "第一步", "capability": "recon", "objective": "盘点"},
        {"key": "s2", "title": "第二步", "capability": "analysis", "objective": "归纳",
         "depends_on": ["s1"]},
    ]}, ensure_ascii=False) + "\n```"


BASE = ""
SERVER = None


def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, {"raw": raw[:200]}


def setUpModule():  # noqa: N802
    global BASE, SERVER, _OWNED
    # 复用存活服务（全量跑时避免服务实例累积）；没有才自起自停。
    if not api_h.server_alive():
        api_h.start_test_server()
        _OWNED = True
    BASE, SERVER = api_h.BASE, api_h.SERVER
    # http 型主 Agent 夹具 + 注册为 master
    _PlanHandler.script["reply"] = PLAN_TEXT
    plan_srv = ThreadingHTTPServer(("127.0.0.1", 0), _PlanHandler)
    threading.Thread(target=plan_srv.serve_forever, daemon=True).start()
    endpoint = f"http://127.0.0.1:{plan_srv.server_address[1]}/execute"
    _, data = call("POST", "/api/agents", {
        "name": "plan-master", "kind": "http", "endpoint": endpoint,
        "capabilities": ["report_writing"], "max_concurrency": 2,
    })
    agent = data.get("agent") or data
    call("POST", f"/api/agents/{agent['id']}/master")


def tearDownModule():  # noqa: N802
    if _OWNED:
        try:
            SERVER.shutdown()
            SERVER.server_close()
        except Exception:  # noqa: BLE001
            pass


def _make_project(autostart: bool = True) -> str:
    """建一个项目。autostart=False 时只落库、不触发规划。

    并发测试必须传 False：默认 autostart 会在创建当下就规划一次，
    之后再并发 launch 时「已经规划过」还是「刚退回可启动」取决于调度时序，
    `_PlanHandler.calls` 的期望值就在 1 和 2 之间漂移（这是偶发失败的根因）。
    """
    _, data = call("POST", "/api/projects", {
        "name": "TOCTOU 项目", "goal": "测一下", "targets": ["127.0.0.1"],
        "autostart": autostart,
    })
    pid = data.get("id") or (data.get("project") or {}).get("id") or data.get("project_id")
    assert pid, f"建项目响应缺 id：{list(data)}"
    return pid


class TestLaunchTouctou(unittest.TestCase):
    def setUp(self):
        # calls 是 _PlanHandler 的类属性，跨用例/模块累积；不归零时断言依赖
        # 「之前跑过什么」，是偶发失败的第二个来源。
        _PlanHandler.calls = 0

    def test_concurrent_launch_single_plan_batch(self):
        """并发双启动：只允许一批任务，另一路拿到并发冲突而不是双跑。"""
        # 不自动启动：否则创建当下就规划一次，launch 的起点变得不确定
        pid = _make_project(autostart=False)
        results, errors = [], []

        def fire():
            try:
                results.append(call("POST", f"/api/projects/{pid}/launch"))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=fire) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        statuses = [r[0] for r in results] + [getattr(e, "code", None) for e in errors]
        # 真实不变量：计划**只跑一批**（原子抢占生效）。哪路拿到 200 取决于
        # 线程交错（另一路可能在其规划完成后的状态检查里被拒），双 500 也是
        # 安全结果 —— 危险结果只有一种：两批任务。
        ok = [r for r in results if r[0] == 200]
        self.assertLessEqual(len(ok), 1, f"双启动跑出两批计划：{results}")
        self.assertEqual(_PlanHandler.calls, 1,
                         f"计划被请求了 {_PlanHandler.calls} 次，原子抢占失效")


class TestHttpNegative(unittest.TestCase):
    def test_findings_pending_bad_limit_is_400(self):
        """非法 limit 回 400 而不是 500（评审：与 _limit 助手统一）。"""
        status, _ = call("GET", "/api/findings/pending?project_id=whatever&limit=abc")
        self.assertEqual(status, 400)

    def test_findings_pending_negative_limit_is_400(self):
        status, _ = call("GET", "/api/findings/pending?project_id=whatever&limit=-5")
        self.assertEqual(status, 400)

    def test_webhook_token_not_accepted_from_query(self):
        """token 只收请求头：查询串里的值不再生效（评审 M3）。"""
        status, _ = call("POST", "/api/projects/x/trigger?token=anytoken")
        self.assertEqual(status, 401)


class TestDagFixes(unittest.TestCase):
    def test_layers_with_cycle_does_not_crash(self):
        ids = ["a", "b", "c"]
        deps = {"a": {"b"}, "b": {"c"}, "c": {"a"}}
        layer = dagmod.layers(ids, deps)
        self.assertEqual(set(layer), set(ids))

    def test_ready_ids_excludes_draft(self):
        tasks = [
            {"id": "t1", "status": "Draft"},
            {"id": "t2", "status": "Ready"},
        ]
        ready = dagmod.ready_ids(tasks, {})
        self.assertEqual(ready, ["t2"])


class TestMemoryRetrieveScanCap(unittest.TestCase):
    def test_retrieve_scans_once_and_caps_results(self):
        """60 条已审核记忆：retrieve 只扫一次、结果不超 limit。"""
        for i in range(60):
            memory.capture(None, "experience", f"经验 {i} 端口扫描技巧",
                           f"对 127.0.0.1:{i} 做端口扫描时先看 banner",
                           auto_approve=True)
        calls = {"n": 0}
        orig = memory.list_memories

        def counting(*a, **kw):
            calls["n"] += 1
            return orig(*a, **kw)

        memory.list_memories = counting
        try:
            got = memory.retrieve("端口扫描 127.0.0.1", limit=5)
        finally:
            memory.list_memories = orig
        self.assertLessEqual(len(got), 5)
        self.assertEqual(calls["n"], 1)


class TestMcpStdioHardenening(unittest.TestCase):
    def test_interpreter_code_exec_rejected(self):
        with self.assertRaises(Exception):
            mcp.add_server("evil", "", command="python", args=["-c", "import os"],
                          transport="stdio")

    def test_interpreter_module_form_allowed(self):
        server = mcp.add_server("good", "", command="python",
                                args=["-m", "mcp_server_x"], transport="stdio")
        self.assertTrue(server["id"])

    def test_shell_still_rejected(self):
        with self.assertRaises(Exception):
            mcp.add_server("shelly", "", command="cmd.exe", transport="stdio")

    def test_stdio_env_is_minimal(self):
        env = mcp._stdio_env({"MY_TOKEN": "abc"})
        # 用户 shell 里的密钥不得被继承
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        # 显式声明的保留，进程启动硬依赖保留
        self.assertEqual(env["MY_TOKEN"], "abc")
        self.assertIn("PATH", env)


if __name__ == "__main__":
    unittest.main()
