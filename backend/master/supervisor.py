"""Supervisor：监控执行情况（超时、Agent 健康、长时间无进展）。"""
from __future__ import annotations

import socket
from datetime import datetime
from urllib.parse import urlparse

from .. import db, registry
from ..events import bus


def _age_seconds(ts: str) -> float:
    try:
        started = datetime.fromisoformat(ts)
        return (datetime.now(started.tzinfo) - started).total_seconds()
    except (TypeError, ValueError):
        return 0.0


_OFFLINE_CACHE: dict[str, bool] = {}


def _worker_offline(worker_id: str) -> bool:
    """这个 Worker 是否已被判定离线（心跳超时）。

    一次 tick 里可能有很多执行记录属于同一个 Worker，这里做一层小缓存，
    避免每条执行都查一次库。缓存只在单次 ``check_timeouts()`` 调用内有效。
    """
    if not worker_id:
        return False
    if worker_id in _OFFLINE_CACHE:
        return _OFFLINE_CACHE[worker_id]
    row = db.q1(
        "SELECT status FROM workers WHERE id=?",
        (worker_id,),
    )
    offline = bool(row) and str(row.get("status") or "") == "offline"
    _OFFLINE_CACHE[worker_id] = offline
    return offline


def check_timeouts() -> list[dict]:
    """超时的执行实例标记失败，返回需要上层重规划的任务。

    只认「当前这次执行」（tasks.current_execution_id）：旧 attempt 的 execution
    即使还挂着 Running，也不该把已经在跑新 attempt 的任务判超时。

    租约（claim lease）语义：拉取 Worker 领活时带租约（executions.lease_until，
    心跳续约）。有租约的执行**只看租约**——租约有效说明 Worker 还在干活，
    跑多久都不判超时（CLI 长任务常超 120s，被平台误杀就是这个原因）；
    租约过期说明 Worker 失联，立即回收。没租约的（native / push / 老数据）
    维持按 started_at + task_timeout 的老逻辑。
    """
    timeout = db.setting_int("orchestrator.task_timeout", 120)
    _OFFLINE_CACHE.clear()  # 每次巡检重新判定，别拿上一轮的结论
    running = db.q(
        "SELECT e.*, t.status AS task_status, t.current_execution_id AS current_exec "
        "FROM executions e JOIN tasks t ON t.id = e.task_id WHERE e.status='Running'"
    )
    stale: list[dict] = []
    seen: set[str] = set()
    for execution in running:
        # 任务已经不在执行态（Completed/Failed/Cancelled/Ready…）就不用再判超时
        if execution.get("task_status") not in ("Assigned", "Running"):
            continue
        current = str(execution.get("current_exec") or "")
        if current and current != execution["id"]:
            # 这不是当前执行，只把这条旧记录收掉，不动任务
            db.x(
                "UPDATE executions SET status='Interrupted', finished_at=?, error=? WHERE id=?",
                (db.now(), "已被新一次执行取代，旧执行作废", execution["id"]),
            )
            continue
        lease_until = str(execution.get("lease_until") or "")
        if lease_until:
            expired, why = True, ""
            try:
                lease_dt = datetime.fromisoformat(lease_until)
                expired = datetime.now(lease_dt.tzinfo) >= lease_dt
                why = f"租约已过期（{lease_until} 未续约），Worker 失联回收"
            except (TypeError, ValueError):
                why = f"租约时间无法解析（{lease_until}），按超时回收"
            if not expired:
                # 租约还在，但持有它的 Worker 心跳早就断了：等租约自然到期（可能
                # 长达一小时）会让任务一直卡在 Assigned，而 Worker 已经确定不在。
                # 心跳超时是最可靠的「人已经不在了」信号，就地回收。
                owner = str(execution.get("worker_id") or execution.get("agent_id") or "")
                if not (owner and _worker_offline(owner)):
                    continue
                why = "Worker 心跳已超时离线，租约提前回收"
        else:
            if _age_seconds(execution["started_at"]) <= timeout:
                continue
            why = f"超过 {timeout}s 未返回"
        changed = db.x(
            "UPDATE executions SET status='Timeout', finished_at=?, error=? WHERE id=? AND status='Running'",
            (db.now(), why, execution["id"]),
        )
        if changed != 1:
            continue
        if execution.get("agent_id"):
            registry.record_result(str(execution["agent_id"]), False, 0)
        task = db.q1("SELECT * FROM tasks WHERE id=?", (execution["task_id"],))
        if task and task["id"] not in seen:
            seen.add(task["id"])
            task["_timeout_reason"] = why
            stale.append(task)
            bus.publish(
                "task.lease_expired" if lease_until else "task.timeout",
                f"执行超时：{task['title']}（{why}）",
                project_id=execution["project_id"],
                task_id=task["id"],
                actor="Supervisor",
                level="warn",
                payload={"execution_id": execution["id"], "timeout": timeout,
                         "reason": why, "leased": bool(lease_until)},
            )
    return stale


def _settle(agent: dict, status: str, detail: str) -> dict:
    """统一落状态 + 发事件：TCP 探测与心跳两条路径的结果形状保持一致。"""
    ok = status == "online"
    db.x("UPDATE agents SET status=?, last_health_at=? WHERE id=?", (status, db.now(), agent["id"]))
    bus.publish(
        "agent.health",
        f"{agent['name']} 健康检查：{detail}",
        actor="Supervisor",
        level="info" if ok else "warn",
        payload={"agent_id": agent["id"], "ok": ok, "detail": detail},
    )
    return {"ok": ok, "detail": detail, "status": status}


def _pull_worker_health(agent: dict) -> dict:
    """拉取型 Worker 不监听端口：健康度只能看心跳。

    这类 Worker 是「自己来 claim」的，端点写的是 `cli://dsh` 这种身份标记而不是地址。
    早期把它丢进 TCP 探测，`urlparse` 会解析出 host=dsh、port=80，
    然后对 `dsh` 做 DNS 解析，必然 gaierror —— 于是心跳明明新鲜，界面却刷「不可达」。
    """
    from .. import workers as workers_mod  # 延迟导入：workers 只在 report 时才反向依赖 engine

    worker = workers_mod.get(agent["id"])
    if not worker:
        return _settle(agent, "offline", "拉取型 Worker 未登记（重启桥即可重新注册）")
    limit = workers_mod.HEARTBEAT_TIMEOUT
    last = str(worker.get("last_heartbeat") or "").strip()
    if not last:
        return _settle(agent, "offline", f"拉取型 Worker 从未上报心跳（上限 {limit}s）")
    age = max(0, int(_age_seconds(last)))
    if worker.get("status") == "offline" or age > limit:
        return _settle(agent, "offline", f"拉取型 Worker 心跳中断 {age}s（上限 {limit}s）")
    return _settle(agent, "online", f"拉取型 Worker 心跳正常（{age}s 前，上限 {limit}s）")


def health_check(agent_id: str) -> dict:
    agent = registry.get_agent(agent_id)
    if not agent:
        return {"ok": False, "detail": "Agent 不存在"}
    kind = (agent.get("kind") or "").lower()
    endpoint = (agent.get("endpoint") or "").strip()

    if kind == "native":
        # native 运行时不再作为 Agent 种子下发，但保留这条分支：
        # 老库升级上来的数据里可能还有 kind='native' 的行，
        # 它们没有监听端口，探 TCP 只会得到假故障。
        db.x("UPDATE agents SET status='online', last_health_at=? WHERE id=?", (db.now(), agent_id))
        return {"ok": True, "detail": "内置运行时始终可用"}

    # 拉取型 Worker（kind=remote 或 cli:// 端点）没有监听端口，探 TCP 只会得到假故障
    if kind == "remote" or endpoint.startswith("cli://"):
        return _pull_worker_health(agent)

    if not endpoint:
        return _settle(agent, "offline", "未配置 endpoint")

    try:
        parsed = urlparse(endpoint if "://" in endpoint else "http://" + endpoint)
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return _settle(agent, "offline", f"endpoint 无法解析：{endpoint[:80]}")
    if not host:
        return _settle(agent, "offline", f"endpoint 解析不出主机：{endpoint[:80]}")

    try:
        with socket.create_connection((host, port), timeout=2.5):
            detail = f"{host}:{port} 可达"
    except (OSError, socket.timeout) as exc:
        return _settle(agent, "offline", f"{host}:{port} 不可达：{type(exc).__name__}")
    return _settle(agent, "online", detail)
