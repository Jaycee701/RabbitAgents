"""RabbitAgents 启动入口。

用法：
    python run.py                # 启动并自动打开浏览器
    python run.py --no-browser   # 只启动服务
    python run.py --port 8123
"""
from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

# 控制台默认是 GBK：banner 里的「·」和「……」在部分 Windows 终端会直接
# UnicodeEncodeError 把启动流程打断。统一按 UTF-8 输出，编不出的字符替换掉。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001 - 老版本 / 重定向到不支持的对象时忽略
        pass

from backend import api, config  # noqa: E402


def banner(host: str, port: int) -> None:
    line = "=" * 58
    print(line)
    print("  RabbitAgents · Autonomous Multi-Agent Orchestration")
    print(f"  控制台   http://{host}:{port}")
    print(f"  数据文件 {config.DB_PATH}")
    # 非回环绑定 = 控制台对局域网开放：本平台无鉴权（本机请求即 admin），
    # 且 agent.freedom 默认 true 时策略链整体旁路。绑 0.0.0.0 前必须看清这条。
    if host not in ("127.0.0.1", "localhost", "::1"):
        print(line)
        print("  [!] 警告：绑定非回环地址，控制台无鉴权且策略链默认旁路，")
        print("      等同于把本机管理员 shell 暴露到网络。仅限可信内网！")
        print("      多人/公网场景请在前面挂反向代理鉴权，或先设")
        print("      agent.freedom=false 并配置 security.policy。")
        print(line)
    # 主 Agent 就是「大脑」：规划由它做，平台不再内置模型端点。
    # 这里只报状态，不在这里 init_db 之外做副作用 —— 池子是空的也一样能起服务，
    # 只是建项目时会被 plan_project 拒绝（见 core.plan_project 的报错）。
    try:
        from backend import db, registry

        db.init_db()
        master = registry.get_master()
        who = master["name"] if master else "未设置（建项目需先到 Agent 池指定）"
    except Exception as exc:  # noqa: BLE001 - banner 不该因为查状态而让服务起不来
        who = f"（读取失败：{type(exc).__name__}）"
    print(f"  主 Agent {who}")
    print(line)
    print("  Ctrl+C 停止服务")
    print()


def main() -> int:
    parser = argparse.ArgumentParser(description="RabbitAgents")
    parser.add_argument("--port", type=int, default=config.PORT)
    parser.add_argument("--host", default=config.HOST)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    config.PORT = args.port
    config.HOST = args.host

    try:
        server = api.serve()
    except OSError as exc:
        print(f"[x] 启动失败：{exc}")
        print("    端口被占用时可用 --port 指定其它端口")
        return 1

    banner(args.host, args.port)
    # MCP 掉线自愈：Burp 通常比平台晚开。没这个循环，用户勾了 MCP 之后必须
    # 回设置页手动点刷新才生效，中间那段就是「勾了没用」的观感。
    try:
        from backend import mcp as _mcp

        _mcp.start_health_loop(60.0)
    except Exception as exc:  # noqa: BLE001 - 自愈起不来不该拦住服务
        print(f"[!] MCP 自愈未启动：{type(exc).__name__}: {exc}")
    if not args.no_browser:
        # 监听 0.0.0.0/:: 时浏览器要连回环地址：直接打开 http://0.0.0.0:8000
        # 在 Windows 上是 ERR_ADDRESS_INVALID，用户以为服务没起来。
        open_host = args.host
        if open_host in ("0.0.0.0", "::", "[::]", ""):
            open_host = "127.0.0.1"
        threading.Thread(
            target=lambda: (time.sleep(0.9), webbrowser.open(f"http://{open_host}:{args.port}")),
            daemon=True,
        ).start()
    try:
        server.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        print("\n[·] 正在停止……")
    finally:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
