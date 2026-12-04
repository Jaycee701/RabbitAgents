#!/usr/bin/env python3
"""最小 stdio MCP server：给 backend/mcp.py 的 stdio 传输做测试替身。

协议：stdin/stdout 各一行 JSON-RPC 2.0（MCP 的 stdio 传输就是这么朴素）。
故意实现两个工具：echo（成功）和 fail（isError=true），覆盖成功与失败两条解析路径。
"""
from __future__ import annotations

import json
import sys

TOOLS = [
    {
        "name": "echo",
        "description": "原样返回传入的 text",
        "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
    },
    {
        "name": "fail",
        "description": "总是返回 isError=true",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def send(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    # 父进程按 utf-8 解码，子进程若按系统默认（Windows 常是 GBK）输出就会变成 \ufffd。
    # 显式对齐 UTF-8，别指望环境变量。
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        mid = msg.get("id")
        if mid is None:          # 通知（notifications/initialized 等）不用回
            continue
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake-stdio", "version": "0.1.0"},
            }})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments") or {}
            if name == "echo":
                send({"jsonrpc": "2.0", "id": mid, "result": {
                    "content": [{"type": "text", "text": "echo: " + str(arguments.get("text", ""))}],
                }})
            elif name == "fail":
                send({"jsonrpc": "2.0", "id": mid, "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": "故意失败"}],
                }})
            else:
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown tool {name}"}})
        else:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found"}})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
