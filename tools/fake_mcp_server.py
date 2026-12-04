"""一个最小的 MCP Server（HTTP JSON-RPC 2.0），用来验证 RabbitAgents 的 MCP 网关。

它提供的工具故意做得简单可核对：
    echo(text)        原样回显
    add(a, b)         两数相加
    secret_scan(text) 演示"会碰敏感数据"的工具，用来观察策略与审批是否也管住 MCP

用法：
    python tools/fake_mcp_server.py --port 8901
    curl -s -X POST http://127.0.0.1:8901/ -H 'Content-Type: application/json' \
         -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'

注意：这是测试替身，不是生产实现（无鉴权、无并发控制）。
"""
from __future__ import annotations

import argparse
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SESSION = "demo-session-1"

TOOLS = [
    {
        "name": "echo",
        "description": "原样回显传入的 text",
        "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
    },
    {
        "name": "add",
        "description": "两个数字相加，返回和",
        "inputSchema": {
            "type": "object",
            "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
            "required": ["a", "b"],
        },
    },
    {
        "name": "secret_scan",
        "description": "模拟对一段文本做敏感信息扫描（应该被策略当成主动动作）",
        "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}},
    },
]


def call_tool(name: str, args: dict) -> dict:
    if name == "echo":
        return {"content": [{"type": "text", "text": str(args.get("text", ""))}]}
    if name == "add":
        try:
            return {"content": [{"type": "text", "text": str(float(args["a"]) + float(args["b"]))}]}
        except (KeyError, TypeError, ValueError):
            return {"isError": True, "content": [{"type": "text", "text": "a 与 b 必须是数字"}]}
    if name == "secret_scan":
        text = str(args.get("text", ""))
        hits = [w for w in ("password", "token", "secret", "AKIA") if w.lower() in text.lower()]
        return {"content": [{"type": "text", "text": f"命中 {len(hits)} 个敏感词：{', '.join(hits) or '无'}"}]}
    return {"isError": True, "content": [{"type": "text", "text": f"未知工具 {name}"}]}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def _send(self, payload: dict, status: int = 200, session: str | None = None) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        if session:
            self.send_header("Mcp-Session-Id", session)
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        try:
            req = json.loads(self.rfile.read(length).decode("utf-8", "replace") or "{}")
        except ValueError:
            self._send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "解析失败"}})
            return
        rid = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}
        session = None

        if method == "initialize":
            session = SESSION
            result = {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake-mcp", "version": "0.1.0"},
            }
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            if self.headers.get("Mcp-Session-Id") != SESSION:
                self._send({"jsonrpc": "2.0", "id": rid,
                            "error": {"code": -32600, "message": "缺少 Mcp-Session-Id，请先 initialize"}})
                return
            result = call_tool(str(params.get("name") or ""), params.get("arguments") or {})
        else:
            self._send({"jsonrpc": "2.0", "id": rid,
                        "error": {"code": -32601, "message": f"不支持的方法 {method}"}})
            return

        self._send({"jsonrpc": "2.0", "id": rid, "result": result}, session=session)


def serve(port: int) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    return server


def main() -> int:
    parser = argparse.ArgumentParser(description="最小 MCP Server 测试替身")
    parser.add_argument("--port", type=int, default=8901)
    args = parser.parse_args()
    server = serve(args.port)
    print(f"fake MCP server 已启动：http://127.0.0.1:{args.port}/  工具 {[t['name'] for t in TOOLS]}")
    print("Ctrl+C 停止")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
