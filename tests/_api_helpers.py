"""API 测试共享助手：进程内真服务的启动 + HTTP 调用工具。

为什么单独一个模块（2026-12-02 优化）
------------------------------------
`test_master_planning` 以前直接转发 `api_test.setUpModule()` 复用 test_api 的
服务实例——两个模块被顺序耦合，任何一边单独跑或 discover 全量跑时序变化都会炸。
抽到这里后：各自 `setUpModule` 调 `start_test_server()` 自起自停，互不依赖。

健康检查也从 5s 放宽到 15s + 失败重试：全量 discover 时 40+ 模块各自留下的
守护线程/HTTP 服务会拖慢进程，5s 窗口偶发超时（基线代码同样复现，非新引入）。
"""
from __future__ import annotations

import json
import socket
import threading
import time
import urllib.error
import urllib.request

from backend import api, config, db, policy

BASE = ""
SERVER = None

TEST_AGENT_ID = "ag_test_local"
TEST_AGENT_CAPS = [
    "recon", "http_probe", "port_scan", "header_audit", "path_discover",
    "analysis", "risk_assess", "report_writing", "text_summarize", "file_inventory",
    "code_review", "data_analysis", "reasoning", "mcp",
]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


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


def server_alive() -> bool:
    """探一下进程内服务是否还活着（跨模块复用判断）。"""
    try:
        return call("GET", "/api/health")[0] == 200
    except Exception:  # noqa: BLE001
        return False


def start_test_server() -> None:
    """起进程内真服务并等就绪（15s + 3 次重试，全量跑下更稳）。

    注意：全量 discover 时多个模块都会调这里，各自起服务会累积守护线程
    拖垮进程 —— 调用方应先 `server_alive()` 判断、存活就复用（2026-12-02 优化）。
    """
    global BASE, SERVER
    db.init_db()
    db.reset_all()
    for key, value in (
        ("security.policy", ""),
        ("security.allow_active_scan_in_scope", "true"),
        ("security.require_approval_out_of_scope", "true"),
        ("quota.project_token_budget", "0"),
        ("report.default_template", "security"),
    ):
        db.set_setting(key, value)
    policy.limiter.reset()
    config.PORT = _free_port()
    BASE = f"http://127.0.0.1:{config.PORT}"
    SERVER = api.serve()
    threading.Thread(target=SERVER.serve_forever, daemon=True).start()
    deadline = time.time() + 15
    strikes = 0
    while time.time() < deadline:
        try:
            if call("GET", "/api/health")[0] == 200:
                return
            strikes += 1
        except Exception:  # noqa: BLE001 - 连接被拒/超时都算未就绪
            strikes += 1
        if strikes >= 3 and time.time() > deadline - 8:
            # 连续失败且时间将尽：再给一个短窗口，避免最后 1s 的抖动误判
            time.sleep(0.5)
            strikes = 0
        time.sleep(0.1)
    raise RuntimeError("测试服务未能启动（15s 内未就绪）")


def wait_project(pid, timeout=90, approve=True):
    """等项目收敛；需要时自动批准挂起的审批。"""
    deadline = time.time() + timeout
    project = {}
    while time.time() < deadline:
        time.sleep(0.5)
        _, body = call("GET", "/api/projects/" + pid)
        project = body.get("project") or {}
        if approve:
            for row in project.get("approvals") or []:
                if row.get("status") == "pending":
                    call("POST", f"/api/approvals/{row['id']}/decide", {"approve": True})
        if project.get("status") in ("Completed", "Partially Completed", "Failed", "Cancelled"):
            return project
    raise AssertionError(f"项目未在 {timeout}s 内收敛，最后状态 {project.get('status')}")


def ensure_test_agent(make_master: bool = False) -> str:
    """确保测试执行器存在并在线。返回 agent_id。

    **默认不设为主 Agent**：现在拆解与分派都归主 Agent，
    一旦设了主 Agent，平台就会把「拆解目标」这件事交给它 ——
    而测试夹具是个 native 执行器，给不出 JSON 计划，项目会创建失败。
    要测主 Agent 规划的场景请用 http 型夹具。
    """
    status, body = call("GET", "/api/agents")
    if body.get("agents") is not None:
        existing = next((a for a in body["agents"] if a["id"] == TEST_AGENT_ID), None)
        if existing:
            call("PATCH", f"/api/agents/{TEST_AGENT_ID}", {"status": "online"})
        else:
            db.insert(
                "INSERT INTO agents(id, name, kind, endpoint, capabilities, tools, status, "
                "max_concurrency, registered_at, last_health_at, meta, role, parent_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (TEST_AGENT_ID, "测试执行器", "native", "", db.jdumps(TEST_AGENT_CAPS),
                 db.jdumps([]), "online", 4, db.now(), db.now(),
                 db.jdumps({"runtime": "test"}), "worker", ""),
            )
            db.x("INSERT OR IGNORE INTO agent_metrics(agent_id, updated_at) VALUES(?,?)",
                 (TEST_AGENT_ID, db.now()))
    if make_master:
        call("POST", f"/api/agents/{TEST_AGENT_ID}/master", {})
    return TEST_AGENT_ID


def drop_test_agent() -> None:
    """摘掉测试执行器（连同主 Agent 身份）。"""
    call("DELETE", f"/api/agents/{TEST_AGENT_ID}")
