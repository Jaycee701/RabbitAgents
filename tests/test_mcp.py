"""MCP 网关：工具发现、能力映射、调用、以及与安全层的联动。

跑在一个真实的进程内 HTTP JSON-RPC 服务上（tools/fake_mcp_server.py），
不是 mock 返回值 —— 握手、Session 头、错误码都走真实链路。
"""
from __future__ import annotations

import queue
import sys
import threading
import unittest
from pathlib import Path

from backend import db, mcp, policy, security
from tools import fake_mcp_server

ROOT = Path(__file__).resolve().parent.parent


class McpTestBase(unittest.TestCase):
    server = None
    thread = None
    port = 0

    @classmethod
    def setUpClass(cls):
        db.init_db()
        db.reset_all()
        db.set_setting("security.policy", "")
        import socket

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            cls.port = int(sock.getsockname()[1])
        cls.server = fake_mcp_server.serve(cls.port)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=3)
        db.set_setting("security.policy", "")
        policy.limiter.reset()

    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"


class TestRegistration(McpTestBase):
    def setUp(self):
        db.x("DELETE FROM mcp_servers")
        db.set_setting("security.policy", "")

    def test_add_and_discover(self):
        server = mcp.add_server("fake", self.url())
        self.assertEqual(server["name"], "fake")
        self.assertEqual(server["tools"], [])
        refreshed = mcp.refresh(server["id"])
        names = {t["name"] for t in refreshed["tools"]}
        self.assertEqual(names, {"echo", "add", "secret_scan"})
        self.assertIn("3 个工具", refreshed["last_status"])

    def test_duplicate_name_rejected(self):
        mcp.add_server("dup", self.url())
        with self.assertRaises(mcp.McpError):
            mcp.add_server("dup", self.url())

    def test_missing_fields_rejected(self):
        with self.assertRaises(mcp.McpError):
            mcp.add_server("", self.url())
        with self.assertRaises(mcp.McpError):
            mcp.add_server("x", "")

    def test_unreachable_server_records_failure_without_raising(self):
        server = mcp.add_server("dead", "http://127.0.0.1:1/")
        refreshed = mcp.refresh(server["id"])
        self.assertIn("失败", refreshed["last_status"])
        self.assertEqual(refreshed["tools"], [])

    def test_remove(self):
        server = mcp.add_server("gone", self.url())
        self.assertTrue(mcp.remove_server(server["id"]))
        self.assertIsNone(mcp.get_server(server["id"]))
        self.assertFalse(mcp.remove_server(server["id"]))


class TestCapabilityNames(McpTestBase):
    def test_roundtrip(self):
        cap = mcp.to_capability("fake", "echo")
        self.assertEqual(cap, "mcp:fake:echo")
        self.assertEqual(mcp.parse_capability(cap), ("fake", "echo"))

    def test_rejects_malformed(self):
        self.assertIsNone(mcp.parse_capability("http_probe"))
        self.assertIsNone(mcp.parse_capability("mcp:onlyname"))
        self.assertIsNone(mcp.parse_capability("mcp::tool"))

    def test_capabilities_only_from_enabled_servers(self):
        db.x("DELETE FROM mcp_servers")
        server = mcp.add_server("fake", self.url())
        mcp.refresh(server["id"])
        self.assertIn("mcp:fake:echo", mcp.capabilities())
        mcp.set_enabled(server["id"], False)
        self.assertNotIn("mcp:fake:echo", mcp.capabilities())


class TestCalling(McpTestBase):
    def setUp(self):
        db.x("DELETE FROM mcp_servers")
        self.server_row = mcp.add_server("fake", self.url())
        mcp.refresh(self.server_row["id"])

    def test_call_echo(self):
        result = mcp.call("mcp:fake:echo", {"text": "你好"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["output"], "你好")
        self.assertEqual(result["data"]["mcp"]["tool"], "echo")

    def test_call_add(self):
        result = mcp.call("mcp:fake:add", {"a": 2, "b": 40})
        self.assertEqual(result["output"], "42.0")

    def test_session_header_threaded_through(self):
        """initialize 拿到的 Mcp-Session-Id 必须带到后续 tools/call，否则真服务器会 400。"""
        stored = mcp.get_server(self.server_row["id"])
        self.assertEqual(stored["headers"].get("Mcp-Session-Id"), fake_mcp_server.SESSION)

    def test_unknown_tool_refused_locally(self):
        with self.assertRaises(mcp.McpError) as ctx:
            mcp.call("mcp:fake:nope", {})
        self.assertIn("先刷新工具列表", str(ctx.exception))

    def test_unknown_server_refused(self):
        with self.assertRaises(mcp.McpError):
            mcp.call("mcp:ghost:echo", {})

    def test_bad_capability_name(self):
        with self.assertRaises(mcp.McpError):
            mcp.call("http_probe", {})

    def test_tool_error_becomes_not_ok(self):
        result = mcp.call("mcp:fake:add", {"a": "x", "b": "y"})
        self.assertFalse(result["ok"])


class TestSecurityIntegration(McpTestBase):
    """MCP 工具必须和内建能力吃同一套策略，不能成为旁路。"""

    def setUp(self):
        db.x("DELETE FROM mcp_servers")
        db.set_setting("security.policy", "")
        policy.limiter.reset()
        server = mcp.add_server("fake", self.url())
        mcp.refresh(server["id"])

    def test_mcp_is_active_risk_by_default(self):
        task = {"capability": "mcp:fake:secret_scan", "payload": {"target": "http://127.0.0.1:8000"}}
        self.assertEqual(security.classify_risk(task), "active")

    def test_denylist_blocks_mcp_tool(self):
        policy.save_policy({"tools": {"deny": ["mcp:fake:secret_scan"]}})
        verdict = policy.check(
            {"capability": "mcp:fake:secret_scan", "risk": "active", "payload": {"target": "http://127.0.0.1:8000"}},
            {"id": "pj_mcp", "targets": ["127.0.0.1"]},
        )
        self.assertFalse(verdict["allowed"])
        self.assertFalse(verdict["need_approval"])  # 硬拒绝
        policy.save_policy({"tools": {"deny": ["exploit", "shell", "sqlmap", "hydra"]}})

    def test_mcp_out_of_scope_needs_approval(self):
        verdict = security.evaluate(
            {"capability": "mcp:fake:echo", "risk": "active", "payload": {"target": "http://10.9.9.9"}},
            {"id": "pj_mcp", "targets": ["127.0.0.1"]},
        )
        self.assertFalse(verdict["allowed"])
        self.assertTrue(verdict["need_approval"])

    def test_mcp_respects_rate_limit(self):
        policy.save_policy({"rate": {"active_per_minute": 1}})
        task = {"capability": "mcp:fake:echo", "risk": "active", "payload": {"target": "http://127.0.0.1:8000"}}
        proj = {"id": "pj_mcp_rate", "targets": ["127.0.0.1"]}
        self.assertTrue(policy.check(task, proj)["allowed"])
        self.assertTrue(policy.check(task, proj)["rate_limited"])
        policy.save_policy({"rate": {"active_per_minute": 60}})


class TestStdioTransport(unittest.TestCase):
    """stdio 传输：真的起一个子进程，走 initialize → tools/list → tools/call。

    用 tools/fake_stdio_mcp.py 当替身，这样「本机没有 WorkBuddy / 没登录」也不会红。
    WorkBuddy 的 workbuddy-subagent-bridge 走的就是这条路。
    """

    def setUp(self):
        db.init_db()
        db.reset_all()
        db.set_setting("security.policy", "")
        self.server = mcp.add_server(
            "fake-stdio", "", transport="stdio",
            command=sys.executable,
            args=[str(ROOT / "tools" / "fake_stdio_mcp.py")],
        )
        self.addCleanup(lambda: mcp.remove_server(self.server["id"]))
        self.server = mcp.refresh(self.server["id"])

    def test_transport_inferred_and_tools_discovered(self):
        server = mcp.get_server(self.server["id"])
        self.assertEqual(server["transport"], "stdio")
        self.assertEqual({t["name"] for t in server["tools"]}, {"echo", "fail"})
        self.assertIn("正常", server["last_status"])

    def test_call_echo_roundtrip(self):
        out = mcp.call("mcp:fake-stdio:echo", {"text": "你好 stdio"})
        self.assertTrue(out["ok"])
        self.assertIn("echo: 你好 stdio", out["output"])

    def test_tool_error_becomes_not_ok(self):
        out = mcp.call("mcp:fake-stdio:fail", {})
        self.assertFalse(out["ok"])
        self.assertIn("故意失败", out["output"])

    def test_capability_name_follows_convention(self):
        self.assertIn("mcp:fake-stdio:echo", mcp.capabilities())

    def test_stdio_requires_command(self):
        with self.assertRaises(mcp.McpError):
            mcp.add_server("no-command", "", transport="stdio")

    def test_missing_binary_recorded_not_raised(self):
        """command 不存在时 refresh 不能抛，要把原因写进 last_status 供界面展示。"""
        bad = mcp.add_server("bad-stdio", "", transport="stdio",
                             command="definitely-not-a-real-binary-xyz")
        self.addCleanup(lambda: mcp.remove_server(bad["id"]))
        refreshed = mcp.refresh(bad["id"])
        self.assertIn("失败", refreshed["last_status"])


class TestSseTransport(unittest.TestCase):
    """旧式 HTTP+SSE 传输：模拟 BurpMCP-Ultra 的协议时序。

    GET / 建立长连接 → 推 event:endpoint（带 sessionId）→ POST JSON-RPC 过去
    返回 202 → 响应从 SSE 流按 id 推回。钩子在真协议上测过（137 个工具全发现），
    这里用 mini server 固定行为，不依赖 Burp 开着。
    """

    @classmethod
    def setUpClass(cls):
        import json as _json
        import socket
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        db.init_db()
        cls.sse_clients: list[queue.Queue] = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                q: queue.Queue = queue.Queue()
                cls.sse_clients.append(q)
                # 先推 endpoint（相对地址，带 sessionId）
                self.wfile.write(b"event: endpoint\ndata: ?sessionId=test-session\n\n")
                self.wfile.flush()
                try:
                    while True:
                        try:
                            msg = q.get(timeout=0.2)
                        except queue.Empty:
                            continue
                        self.wfile.write(f"data: {_json.dumps(msg)}\n\n".encode())
                        self.wfile.flush()
                except (BrokenPipeError, OSError):
                    pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                req = _json.loads(self.rfile.read(n) or b"{}")
                # 和 BurpMCP 一样：POST 只回 202，响应走 SSE
                self.send_response(202)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"Accepted")
                if cls.sse_clients and "id" in req:
                    method = req.get("method")
                    result = {"tools": [{"name": "burp_proxy_history",
                                         "description": "读代理历史",
                                         "inputSchema": {"type": "object"}}]} \
                        if method == "tools/list" else {"ok": True}
                    cls.sse_clients[0].put({"jsonrpc": "2.0", "id": req["id"], "result": result})

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            cls.port = int(sock.getsockname()[1])
        cls.server = ThreadingHTTPServer(("127.0.0.1", cls.port), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        if hasattr(cls, "sid"):
            mcp.close_session(cls.sid)
        cls.thread.join(timeout=3)

    def test_discover_and_call(self):
        # SseSession 的读线程用全局 TIMEOUT 做 socket 超时；测试里临时调小，
        # 否则 tearDown 关连接时要等满 60s。
        old_timeout = mcp.TIMEOUT
        mcp.TIMEOUT = 3
        self.addCleanup(setattr, mcp, "TIMEOUT", old_timeout)
        srv = mcp.add_server("sse-test", f"http://127.0.0.1:{self.port}/", transport="sse")
        type(self).sid = srv["id"]
        self.assertEqual(srv["transport"], "sse")
        tools = mcp.list_tools(srv)
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0]["name"], "burp_proxy_history")
        result = mcp._tool_rpc(srv, "tools/call", {"name": "burp_proxy_history"})
        self.assertTrue(result.get("ok"))

    def test_sse_requires_url(self):
        with self.assertRaises(mcp.McpError):
            mcp.add_server("sse-no-url", "", transport="sse")




if __name__ == "__main__":
    unittest.main()
