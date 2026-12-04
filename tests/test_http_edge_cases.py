"""HTTP 边界与负向路径（2026-12-02 优化补充）。

覆盖评审指出的三个覆盖空洞：
- 请求体边界：MAX_BODY 超限、Content-Type 拒绝、chunked 分块体（以前静默丢空体）；
- 来源校验：Host 非回环 → 403（DNS rebinding 防线）；
- SSE 缺口：回放超过 max_events 时必须发 stream.truncated（客户端才知道没看全）。
"""
from __future__ import annotations

import http.client
import json
import threading
import time
import unittest

from backend import api, config, db
from backend.events import bus
from tests import _api_helpers as api_h


def _raw_request(port: int, method: str, path: str, headers: dict, body: bytes | None = None):
    """绕过 urllib 的便捷封装，发任意原始 HTTP 请求（chunked 测试用）。"""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request(method, path, body=body, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    return resp.status, raw


class HttpEdgeBase(unittest.TestCase):
    port: int = 0
    _owned = False

    @classmethod
    def setUpClass(cls):
        # 复用存活服务（全量跑时避免服务实例累积拖垮进程）；没有才自起。
        if not api_h.server_alive():
            api_h.start_test_server()
            cls._owned = True
        cls.port = config.PORT

    @classmethod
    def tearDownClass(cls):
        if cls._owned:
            srv, thr = api_h.SERVER, None
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:  # noqa: BLE001
                pass


class TestBodyBoundaries(HttpEdgeBase):
    def test_oversized_content_length_rejected(self):
        """Content-Length 超过 MAX_BODY → 400，不落库不解析。"""
        status, raw = _raw_request(
            self.port, "POST", "/api/settings",
            {"Content-Type": "application/json", "Content-Length": str(api.MAX_BODY + 1)},
            b"x" * 16,
        )
        self.assertEqual(status, 400)
        self.assertIn(b"\xe4\xb8\x8a\xe9\x99\x90", raw)  # 「上限」

    def test_wrong_content_type_rejected(self):
        """text/plain 的 POST body 不被解析（CSRF 简单请求通道关闭）。"""
        status, _ = _raw_request(
            self.port, "POST", "/api/settings",
            {"Content-Type": "text/plain", "Content-Length": "2"},
            b"{}",
        )
        self.assertEqual(status, 400)

    def test_chunked_json_body_parsed(self):
        """chunked 分块 POST：以前无 Content-Length 直接当空体（丢 body）。"""
        payload = json.dumps({"name": "chunked-agent", "kind": "http",
                              "endpoint": "http://127.0.0.1:9/x"}).encode()
        # 手工分块：4 字节一块
        chunks = [payload[i:i + 4] for i in range(0, len(payload), 4)] or [b""]
        body = b""
        for c in chunks:
            body += f"{len(c):x}\r\n".encode() + c + b"\r\n"
        body += b"0\r\n\r\n"
        status, raw = _raw_request(
            self.port, "POST", "/api/agents",
            {"Content-Type": "application/json", "Transfer-Encoding": "chunked"},
            body,
        )
        self.assertEqual(status, 200, raw[:200])
        # 真的落库了才算「读到了 body」
        _, data = api_h.call("GET", "/api/agents")
        self.assertIn("chunked-agent", [a["name"] for a in (data.get("agents") or [])])

    def test_chunked_oversized_rejected(self):
        """chunked 总量超 MAX_BODY → 400。"""
        body = b"0\r\n\r\n"  # 先声明一个合法的空 chunk 序列前缀
        # 直接给一个超限块
        chunk = b"y" * (api.MAX_BODY + 1)
        body = f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n0\r\n\r\n"
        status, _ = _raw_request(
            self.port, "POST", "/api/settings",
            {"Content-Type": "application/json", "Transfer-Encoding": "chunked"},
            body,
        )
        self.assertEqual(status, 400)

    def test_get_with_chunked_body_consumed(self):
        """GET 带 chunked body：字节要读干净，否则下一个请求被走私解析。"""
        status, _ = _raw_request(
            self.port, "GET", "/api/health",
            {"Transfer-Encoding": "chunked"},
            b"5\r\nhello\r\n0\r\n\r\n",
        )
        self.assertEqual(status, 200)


class TestSourceGuard(HttpEdgeBase):
    def test_non_loopback_host_rejected(self):
        """Host 头指向外部域名 → 403（DNS rebinding 防线）。"""
        status, _ = _raw_request(
            self.port, "GET", "/api/health",
            {"Host": "evil.example.com"},
        )
        self.assertEqual(status, 403)

    def test_loopback_host_accepted(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/api/health", headers={"Host": "127.0.0.1:12345"})
        resp = conn.getresponse()
        resp.read()
        conn.close()
        self.assertEqual(resp.status, 200)


class TestSseTruncationSignal(unittest.TestCase):
    def test_replay_over_max_emits_truncated_event(self):
        """回放超过 max_events：必须发 stream.truncated，客户端才知道没看全。"""
        db.init_db()
        db.reset_all()
        pid = "pj_sse_edge"
        db.insert(
            "INSERT INTO projects(id,name,goal,targets,status,mode,roe,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (pid, "SSE 边界", "g", "[]", "Draft", "pending", "", db.now(), db.now()),
        )
        for i in range(30):
            bus.publish("task.completed", f"事件 {i}", project_id=pid, level="info")
        events, truncated = bus.replay(project_id=pid, max_events=10)
        self.assertEqual(len(events), 10)
        self.assertTrue(truncated, "超过 max_events 必须置 truncated（前端据此提示没看全）")

    def test_replay_within_max_not_truncated(self):
        db.init_db()
        db.reset_all()
        pid = "pj_sse_edge2"
        db.insert(
            "INSERT INTO projects(id,name,goal,targets,status,mode,roe,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (pid, "SSE 边界", "g", "[]", "Draft", "pending", "", db.now(), db.now()),
        )
        for i in range(5):
            bus.publish("task.completed", f"事件 {i}", project_id=pid, level="info")
        events, truncated = bus.replay(project_id=pid, max_events=10)
        self.assertEqual(len(events), 5)
        self.assertFalse(truncated)


if __name__ == "__main__":
    unittest.main()
