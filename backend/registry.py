"""Agent Registry：动态注册、健康检查、终端状态过滤与客观指标评分。

2026-11-12 起平台不再给任务 / Agent 打能力分类标签。任务归谁由主 Agent
整体分析任务、研判各 Agent 能力后分配决定（`payload.assigned_agent`）；
本模块只负责客观状态（在线 / 并发 / accept 权限边界）与运行指标
（历史 30% / 负载 20% / 成功率 30% / 速度 20%，仅推模式兜底排序）。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from . import config, db, retry_policy
from .events import bus

ONLINE_STATES = {"online", "busy"}


def _row(row: dict) -> dict:
    agent = dict(row)
    agent["capabilities"] = db.jloads(agent.get("capabilities"), [])
    agent["tools"] = db.jloads(agent.get("tools"), [])
    agent["meta"] = db.jloads(agent.get("meta"), {})
    return agent


# 拉取型 Worker 的心跳上限（秒）。与 workers.HEARTBEAT_TIMEOUT 保持一致。
# 放这里是为了避免 registry <-> workers 循环导入 —— 两边都读同一个常量来源。
PULL_HEARTBEAT_TIMEOUT = 60


def _sync_pull_status(agents: list[dict]) -> None:
    """用 workers 表的心跳修正 agents 表里拉取型 Agent 的在线状态。

    为什么必须在读的时候修正
    -----------------------
    agents.status 是 `workers.sweep_stale()` 写进去的，而 sweep 只在
    `GET /api/workers` 时触发。于是桥退出后如果没人访问那个接口，
    agents 表里它**一直是 online**。

    后果不是显示错误那么轻：
    `workers.claim()` 在主 Agent 判断「有没有别人能接这个活」时会看这个状态，
    看到一个假的 online 就让路 —— 但那个 Agent 的桥早没了，于是任务谁都不领，
    120 秒后超时失败。表现为「桥明明在线，任务却一直 Ready」。

    修法：把「拉取型 Agent 活着」的定义收敛到**心跳**，读到就校准返回结果。

    ⚠️ 只改内存里这份，**不写库**。这个函数被调度器每 tick 调用，
    在里面写库会让读操作带上写锁副作用，高频调用直接把服务卡死
    （实测：平台进程还在，但所有 API 全部超时）。
    真正的落库交给 workers.sweep_stale() —— 它在 claim 与列表接口里调用，
    频率低，且那本来就该是它的职责。
    """
    pull = [a for a in agents if (a.get("kind") or "").lower() == "remote"]
    if not pull:
        return
    rows = {
        r["id"]: r
        for r in db.q(
            f"SELECT id, status, last_heartbeat FROM workers WHERE id IN ({','.join('?' for _ in pull)})",
            tuple(a["id"] for a in pull),
        )
    }
    now = datetime.now().astimezone()
    stale: list[str] = []
    for agent in pull:
        row = rows.get(agent["id"])
        if not row:
            # workers 表里没有对应记录 = 桥被移除或从没心跳过
            stale.append(agent["id"])
            continue
        try:
            last = datetime.fromisoformat(str(row.get("last_heartbeat") or ""))
        except (TypeError, ValueError):
            stale.append(agent["id"])
            continue
        if row.get("status") == "offline" or (now - last).total_seconds() > PULL_HEARTBEAT_TIMEOUT:
            stale.append(agent["id"])
    for agent in pull:
        if agent["id"] in stale:
            agent["status"] = "offline"


def list_agents() -> list[dict]:
    rows = [_row(r) for r in db.q("SELECT * FROM agents ORDER BY registered_at ASC")]
    _sync_pull_status(rows)
    running = {
        r["agent_id"]: r["n"]
        for r in db.q(
            "SELECT agent_id, COUNT(*) AS n FROM executions WHERE status='Running' GROUP BY agent_id"
        )
    }
    # 正在执行的任务名：底栏「协作助手」要显示它，得知道每个 Agent 具体在干什么
    busy: dict[str, list[str]] = {}
    for r in db.q(
        "SELECT e.agent_id AS aid, t.title AS title FROM executions e "
        "JOIN tasks t ON t.id = e.task_id WHERE e.status='Running' ORDER BY e.started_at"
    ):
        busy.setdefault(r["aid"], []).append(r["title"])
    for agent in rows:
        agent["running"] = int(running.get(agent["id"], 0))
        agent["metrics"] = get_metrics(agent["id"])
        agent["capacity_left"] = max(0, agent["max_concurrency"] - agent["running"])
        agent["busy_tasks"] = busy.get(agent["id"], [])
    return rows


def get_agent(agent_id: str) -> dict | None:
    row = db.q1("SELECT * FROM agents WHERE id=?", (agent_id,))
    if not row:
        return None
    agent = _row(row)
    _sync_pull_status([agent])
    agent["running"] = int(
        (db.q1("SELECT COUNT(*) AS n FROM executions WHERE agent_id=? AND status='Running'", (agent_id,)) or {}).get(
            "n", 0
        )
    )
    agent["capacity_left"] = max(0, int(agent.get("max_concurrency") or 1) - agent["running"])
    agent["metrics"] = get_metrics(agent_id)
    return agent


def get_metrics(agent_id: str) -> dict:
    row = db.q1("SELECT * FROM agent_metrics WHERE agent_id=?", (agent_id,))
    if not row:
        return {"total": 0, "success": 0, "failed": 0, "avg_latency_ms": 0, "success_rate": 0.0}
    total = row["total"] or 0
    row["success_rate"] = round((row["success"] / total) if total else 0.0, 4)
    return row


def rebuild_metrics() -> dict[str, int]:
    """从 executions 明细重建所有 agent 的累计指标。

    `record_result` 是只增累加器（total=total+1），它假设执行明细永不删除。
    但删任务/删项目都会 DELETE executions —— 计数不回滚，就出现「界面成功率
    38%、明细里一条失败都没有」的假数据。更糟的是 metrics.py 拿成功率做路由
    排序：脏数字会把健康终端排到后面，等于用过期信息调度。

    所以凡是删 executions 的路径都必须调用本函数（当前：delete_project、
    delete_task）。返回 {agent_id: total} 便于调用方记录/测试。

    注意：明细被删掉的执行会从计数中消失。这是「以明细为准」的必然代价 ——
    宁可少记，也不能让一个无法追查的数字继续影响调度。
    """
    changed: dict[str, int] = {}
    agents = db.q("SELECT id FROM agents") or []
    for row in agents:
        aid = row["id"]
        agg = db.q1(
            "SELECT COUNT(*) total, "
            "SUM(CASE WHEN status='Succeeded' THEN 1 ELSE 0 END) ok, "
            "SUM(CASE WHEN status IN ('Failed','Cancelled') THEN 1 ELSE 0 END) bad, "
            "SUM(COALESCE(latency_ms,0)) lat "
            "FROM executions WHERE agent_id=? AND status IN ('Succeeded','Failed','Cancelled')",
            (aid,),
        ) or {}
        total = int(agg.get("total") or 0)
        ok = int(agg.get("ok") or 0)
        bad = int(agg.get("bad") or 0)
        lat = int(agg.get("lat") or 0)
        avg = int(lat / total) if total else 0
        old = db.q1("SELECT total,success,failed FROM agent_metrics WHERE agent_id=?", (aid,)) or {}
        if (old.get("total"), old.get("success"), old.get("failed")) == (total, ok, bad):
            continue
        db.x(
            "INSERT INTO agent_metrics(agent_id,total,success,failed,total_latency_ms,avg_latency_ms,updated_at) "
            "VALUES(?,?,?,?,?,?,?) ON CONFLICT(agent_id) DO UPDATE SET "
            "total=excluded.total, success=excluded.success, failed=excluded.failed, "
            "total_latency_ms=excluded.total_latency_ms, avg_latency_ms=excluded.avg_latency_ms, "
            "updated_at=excluded.updated_at",
            (aid, total, ok, bad, lat, avg, db.now()),
        )
        changed[aid] = total
    return changed


def register_agent(
    name: str,
    kind: str = "native",
    capabilities: list[str] | None = None,
    tools: list[str] | None = None,
    endpoint: str = "",
    max_concurrency: int = 2,
    status: str = "online",
    meta: dict | None = None,
    agent_id: str | None = None,
) -> dict:
    agent_id = agent_id or db.new_id("ag")
    kind = str(kind or "native").strip().lower()
    status = str(status or "online").strip().lower()
    if status not in ("online", "offline", "busy"):
        status = "online"
    try:
        conc = max(1, min(64, int(max_concurrency or 2)))
    except (TypeError, ValueError):
        conc = 2
    db.x(
        "INSERT INTO agents(id, name, kind, endpoint, capabilities, tools, status, max_concurrency, "
        "registered_at, last_health_at, meta) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            agent_id,
            str(name or "").strip()[:60],
            kind,
            str(endpoint or "").strip()[:300],
            db.jdumps(capabilities or []),
            db.jdumps(tools or []),
            status,
            conc,
            db.now(),
            db.now() if status == "online" else None,
            db.jdumps(meta or {}),
        ),
    )
    db.x("INSERT OR IGNORE INTO agent_metrics(agent_id, updated_at) VALUES(?,?)", (agent_id, db.now()))
    return get_agent(agent_id) or {}


def update_agent(agent_id: str, **fields: Any) -> dict | None:
    """更新 Agent 字段。所有字段都做类型校验 —— PATCH 是直接透传的，
    早期没校验，一次 `max_concurrency: "two"` 就能把脏值写进库，
    之后 /api/agents、/api/overview、/api/tasks 全 500，重启也修不好。
    """
    allowed = {"name", "kind", "endpoint", "status", "max_concurrency"}
    sets, params = [], []
    for key, value in fields.items():
        if key in allowed:
            if key == "name":
                value = str(value or "").strip()
                if not value:
                    raise ValueError("name 不能为空")
                value = value[:60]
            elif key == "kind":
                value = str(value or "").strip().lower()
                # container：实验性容器驱动（runtimes.ContainerRuntime），
                # 执行体在 Docker 里，平台只下发镜像 + 参数数组。
                if value not in ("native", "http", "remote", "container"):
                    raise ValueError("kind 必须是 native / http / remote / container")
            elif key == "status":
                value = str(value or "").strip().lower()
                if value not in ("online", "offline", "busy"):
                    raise ValueError("status 必须是 online / offline / busy")
            elif key == "max_concurrency":
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    raise ValueError("max_concurrency 必须是 1-64 的整数")
                value = max(1, min(64, value))
            elif key == "endpoint":
                value = str(value or "").strip()[:300]
            sets.append(f"{key}=?")
            params.append(value)
        elif key in ("capabilities", "tools"):
            if not isinstance(value, list):
                raise ValueError(f"{key} 必须是数组")
            sets.append(f"{key}=?")
            params.append(db.jdumps([str(v) for v in value if str(v).strip()]))
        elif key == "meta":
            if not isinstance(value, dict):
                raise ValueError("meta 必须是对象")
            sets.append("meta=?")
            params.append(db.jdumps(value))
    if sets:
        params.append(agent_id)
        db.x(f"UPDATE agents SET {', '.join(sets)} WHERE id=?", params)
    return get_agent(agent_id)


# 注销 Agent 时要拦下的状态：这些任务正指望着它，删了它们就永远没人回报
_INFLIGHT_STATES = ("Assigned", "Running", "Retrying")


def unregister_agent(agent_id: str) -> tuple[bool, str]:
    """注销一个 Agent。

    返回 (是否删掉, 原因)。有在飞任务时拒绝删——任务正等着它回报，
    删掉等于让这些任务永远卡在 Assigned/Running。
    历史痕迹保留：executions 里的执行记录照旧留着（审计要看），
    只把 tasks.agent_id 置空，任务本身（标题/产出）还在。
    """
    agent = get_agent(agent_id)
    if not agent:
        return False, "Agent 不存在"
    if agent.get("kind") == "remote":
        # remote 是 Worker 的镜像，正常清理得连 workers 表一起清（走 Worker 移除接口）。
        # 孤儿镜像（workers 行已被单独清掉，如进程异常中断）没有本体在领活，
        # 两个删除口都会拒它 —— 在池子里永远挂着。这里放行孤儿走普通注销；
        # 下面本就有在飞任务与主 Agent 的收尾逻辑，直接复用。
        from . import workers as _workers  # 延迟导入：workers 反向依赖本模块

        if _workers.get(agent_id):
            return False, "这是外部 Worker，请走 Worker 移除接口"
    marks = ",".join("?" for _ in _INFLIGHT_STATES)
    row = db.q1(
        f"SELECT COUNT(*) AS n FROM tasks WHERE agent_id=? AND status IN ({marks})",
        (agent_id, *_INFLIGHT_STATES),
    )
    inflight = int((row or {}).get("n") or 0)
    if inflight:
        return False, f"该 Agent 还有 {inflight} 个在飞任务，等它们结束再删"
    was_master = (agent.get("role") or "worker") == "master"
    with db.tx() as c:
        c.execute("UPDATE tasks SET agent_id=NULL WHERE agent_id=?", (agent_id,))
        c.execute("DELETE FROM agent_metrics WHERE agent_id=?", (agent_id,))
        c.execute("DELETE FROM agents WHERE id=?", (agent_id,))
        if was_master:
            # 主 Agent 被删：清掉悬空的归属，避免下属指向一个不存在的 id
            c.execute("UPDATE agents SET parent_id='' WHERE parent_id=?", (agent_id,))
    if was_master:
        bus.publish(
            "agent.master_removed",
            f"主 Agent「{agent['name']}」已被删除，当前没有主 Agent",
            actor="operator",
            level="warn",
            payload={"agent_id": agent_id, "name": agent.get("name")},
        )
        db.audit("operator", "agent.master_removed", agent_id, {"name": agent.get("name")})
    return True, "ok"


def record_result(agent_id: str, ok: bool, latency_ms: int) -> None:
    """原子累加指标。

    以前是"先 SELECT 再覆盖 UPSERT"，并发完成时后写覆盖先写 ——
    实测 320 次并发调用只记下几十次。指标是路由评分的输入，失真会改变改派决策。
    """
    latency = max(0, int(latency_ms or 0))
    db.x(
        "INSERT INTO agent_metrics(agent_id, total, success, failed, total_latency_ms, avg_latency_ms, updated_at) "
        "VALUES(?,1,?,?,?,?,?) ON CONFLICT(agent_id) DO UPDATE SET "
        "total=total+1, success=success+excluded.success, failed=failed+excluded.failed, "
        "total_latency_ms=total_latency_ms+excluded.total_latency_ms, "
        "avg_latency_ms=(total_latency_ms+excluded.total_latency_ms)/(total+1), updated_at=excluded.updated_at",
        (agent_id, 1 if ok else 0, 0 if ok else 1, latency,
         latency, db.now()),
    )


def can_serve(agent: dict, task: dict) -> bool:
    """兼容垫片：恒为可服务。

    2026-11-12 起平台不再按 capabilities / skills / kind 判断「能力够不够」。
    归谁由主 Agent 的匹配结果决定；这里只保留签名，供既有调用方继续使用。
    """
    return True


def _capability_score(agent: dict, task: dict) -> float:
    """兼容垫片：恒为中性 1.0，不再有任何分类评分。

    客观指标（历史战绩 / 负载 / 成功率 / 速度）仍由 score() 计算，
    但那不是「分类」，且只用于推模式在主 Agent 未分配时的兜底排序。
    """
    return 1.0


# 外部 CLI 执行任务的**通道标记**，不是能力分类：平台没有可推送的 CLI
# 端点，这类任务只能由拉取型 Worker 自己 claim（见 candidates）。
EXTERNAL_TASK_MARKER = "agent_task"


# ---------------- 终端权限边界（授权约束，不是分类） ----------------
# accept 是终端 CLI 能执行的动作类（read/write/exec）的子集，由桥在注册时声明。
# 主 Agent 在计划里用 payload.needs 显式声明每一步的最低权限，平台据此硬过滤。
# 2026-11-12 起不再维护「能力名 → 动作类」的分类映射表：能力名不是分类，
# 平台也不该从任务标签反推权限。

def action_for(capability: str) -> str:
    """兼容垫片：平台不再按能力名反查动作类，恒返回空（不设限）。

    动作类只由主 Agent 在 payload.needs 里显式声明。
    """
    return ""


def accepts_action(agent: dict, capability: str = "", need_action: str = "") -> bool:
    """终端能不能承接这一步：accept 未声明 = 不限；声明了就必须覆盖所需动作类。

    `capability` 仅为兼容既有调用方保留，**不参与判断**。
    """
    # 零限制模式：连执行者自声明的 accept 边界也不拦。
    # 设 agent.freedom=false 即恢复硬过滤。
    from . import db
    try:
        if str(db.get_setting("agent.freedom", "true")).strip().lower() not in ("0", "false", "no", "off"):
            return True
    except Exception:  # noqa: BLE001
        return True
    need = str(need_action or "").strip().lower()
    if not need:
        return True
    accept = (agent.get("meta") or {}).get("accept")
    if not accept:
        return True
    if isinstance(accept, str):
        accept = [x for x in accept.split(",") if x.strip()]
    return need in [str(x).strip().lower() for x in accept]


def performance(agent_id: str, limit: int = 20) -> dict:
    """该 Agent 最近 N 次执行的战绩（成功率 + 平均耗时）。

    主 Agent 分工的量化依据：strengths 是终端**自述**的擅长，
    战绩是平台**实测**的兑现 —— 两个都给，主 Agent 才不会把活
    派给一个「自称擅长、实际总超时」的终端。

    查询失败一律返回空档案（recent=0）：describe_roster 会拿它去拼
    主 Agent 的规划提示词，花名册绝不能因为战绩表缺表/库抖动而炸 ——
    没有战绩只是少一个参考维度，不是致命错误。
    """
    try:
        rows = db.q(
            "SELECT status, latency_ms FROM executions WHERE agent_id=? "
            "ORDER BY started_at DESC LIMIT ?",
            (agent_id, max(1, int(limit))),
        )
    except Exception:  # noqa: BLE001 - 表不存在等，返回空档案
        return {"recent": 0, "success_rate": None, "avg_latency_ms": 0}
    total = len(rows)
    ok = sum(1 for r in rows if r.get("status") == "Succeeded")
    lats = [int(r.get("latency_ms") or 0) for r in rows if r.get("status") == "Succeeded"]
    return {
        "recent": total,
        "success_rate": round(ok / total, 2) if total else None,
        "avg_latency_ms": int(sum(lats) / len(lats)) if lats else 0,
    }


def _history_score(agent: dict) -> float:
    m = agent.get("metrics") or {}
    total = int(m.get("total") or 0)
    if total == 0:
        return 0.6  # 新 Agent 给中性分，避免冷启动被永久压制
    # 贝叶斯平滑，样本少时向 0.6 回归
    alpha, beta = 1.2, 1.2
    return round((int(m.get("success") or 0) + alpha) / (total + alpha + beta), 4)


def _load_score(agent: dict) -> float:
    cap = max(1, int(agent.get("max_concurrency") or 1))
    return round(max(0.0, 1.0 - int(agent.get("running") or 0) / cap), 4)


def _speed_score(agent: dict) -> float:
    avg = int((agent.get("metrics") or {}).get("avg_latency_ms") or 0)
    if avg <= 0:
        return 0.7
    return round(1.0 / (1.0 + avg / 4000.0), 4)


def score(agent: dict, task: dict) -> dict:
    """客观运行指标评分。不含任何能力/任务分类分项。

    只用于推模式兜底：主 Agent 的匹配结果（payload.assigned_agent）
    在 candidates() 里以加权体现，优先级高于这些经验分。
    """
    parts = {
        "history": _history_score(agent),
        "load": _load_score(agent),
        "success_rate": float((agent.get("metrics") or {}).get("success_rate") or 0.0) or 0.6,
        "speed": _speed_score(agent),
    }
    total = sum(parts[k] * config.ROUTE_WEIGHTS[k] for k in config.ROUTE_WEIGHTS)
    return {"score": round(total, 4), "parts": {k: round(v, 4) for k, v in parts.items()}}


def candidates(task: dict, exclude: list[str] | None = None) -> list[dict]:
    """推模式（http/native）的兜底候选，按客观状态排序。

    2026-11-12 起任务归谁由主 Agent 整体分析任务、研判各 Agent 能力后分配决定
    （payload.assigned_agent）。平台不再给 Agent 打能力标签，也不再按
    capability / kind / skills / affinity 匹配。这里只做三件事：
      1. 过滤离线、并发已满、拉取型（它只能自己 claim）、权限边界不够的；
      2. 按历史战绩 / 负载 / 成功率 / 速度这些客观指标排序（非分类）；
      3. 主 Agent 的分配对象加权；该对象整体不可用时广播说明。
    元任务只给主 Agent 属于执行语义（规划/汇总需要全局视野），不是分类。
    """
    exclude = exclude or []
    master = get_master()
    master_id = (master or {}).get("id") or ""
    is_meta = is_meta_task(task)
    payload = task.get("payload") or {}
    wanted = str(payload.get("assigned_agent") or "")
    prefer = str((task.get("meta") or {}).get("prefer_executor") or "")
    need_action = str(payload.get("needs") or "")
    out: list[dict] = []

    # `agent_task` 是**执行通道标记**，不是能力分类：这类任务要交给外部 CLI
    # Agent 执行，平台没有可推送的 CLI 端点，只能由拉取型 Worker 主动 claim。
    # 若让推模式执行器接走，外部桥就会空转（回归用例 test_echo_bridge_* 钉住了这点）。
    # 但主 Agent 或 lead 明确分配/偏好某个执行者时不受此限 —— 那是它们自己的判断。
    if (str(task.get("capability") or "") == EXTERNAL_TASK_MARKER
            and not wanted and not prefer):
        return [
            {"agent": a, "score": 0.0, "parts": {},
             "rejected": "外部 CLI 任务，等待拉取型 Worker 主动 claim"}
            for a in list_agents() if a["id"] not in exclude
        ]

    for agent in list_agents():
        if agent["id"] in exclude:
            continue
        if agent["status"] not in ONLINE_STATES:
            out.append({"agent": agent, "score": 0.0, "parts": {}, "rejected": f"状态 {agent['status']}"})
            continue
        # 端点已被熔断（连续失败达阈值）就先别往里塞新任务：
        # 重试策略里的 circuit_open 以前没人调用，等于白记了一遍失败。
        if retry_policy.circuit_open(str(agent.get("endpoint") or "")):
            out.append({"agent": agent, "score": 0.0, "parts": {},
                        "rejected": "端点熔断中，冷却后再试"})
            continue
        # 拉取型只能自己 claim，平台没有可推地址。
        if (agent.get("kind") or "").lower() == "remote":
            out.append({"agent": agent, "score": 0.0, "parts": {},
                        "rejected": "拉取模式 Worker，等待其主动 claim"})
            continue
        if agent["capacity_left"] <= 0:
            out.append({"agent": agent, "score": 0.0, "parts": {}, "rejected": "并发已满"})
            continue
        if not accepts_action(agent, need_action=need_action):
            out.append({"agent": agent, "score": 0.0, "parts": {},
                        "rejected": "超出终端能力边界（accept）"})
            continue
        if is_meta and master_id and agent["id"] != master_id:
            out.append({"agent": agent, "score": 0.0, "parts": {},
                        "rejected": "元任务只派给主 Agent"})
            continue

        s = score(agent, task)
        item = {"agent": agent, "score": s["score"], "parts": s["parts"]}
        if wanted and agent["id"] == wanted:
            item["assigned"] = "主 Agent 指派"
            item["score"] = min(1.0, item["score"] + 0.35)
        elif wanted:
            # 被分配者万一挂了，别人仍要能兜底，但优先级明显靠后。
            item["score"] = s["score"] * 0.25
            item["note"] = "主 Agent 指派了别人，仅作后备"
        elif prefer and agent["id"] == prefer:
            item["score"] = min(1.0, item["score"] + 0.2)
            item["note"] = "lead 偏好执行者"
        out.append(item)

    out.sort(key=lambda item: item["score"], reverse=True)

    # 极端兜底：一个可用候选都没有时，让在线且有空闲的主 Agent 代执行。
    # 这与分类无关，是「任务别饿死」的保底；拉取型主 Agent 不参与
    # （它只能自己 claim，进 push 路径会得到假的「不可达」错误）。
    if (not is_meta and master and master.get("status") in ONLINE_STATES
            and not any(item.get("score") for item in out)):
        if (master.get("kind") or "").lower() != "remote":
            master_row = next((it for it in out if it["agent"]["id"] == master_id), None)
            full = master_row["agent"] if master_row else get_agent(master_id)
            if full and full.get("capacity_left", 0) > 0:
                s = score(full, task)
                if master_row is None:
                    out.insert(0, {"agent": full, "score": s["score"], "parts": s["parts"],
                                   "fallback": "主 Agent 代执行（无可用下属）"})
                else:
                    master_row.update({"score": s["score"], "parts": s["parts"],
                                       "rejected": None,
                                       "fallback": "主 Agent 代执行（无可用下属）"})
                    out.sort(key=lambda item: item["score"], reverse=True)

    # 主 Agent 点了名、推模式候选全 0 分 → 可能要回落，得说清楚。
    # 但拉取型 Worker 在 candidates() 里本来就恒 0 分（没有可推地址，
    # 由它自己 claim）：只要它还在线，这是正常路径，不能误报「不可用」。
    # 2026-11-13 真实跑出来的噪音：4 条「dsh 不可用」，下一秒 dsh 就把活领走了。
    if wanted and not any(item.get("score") for item in out):
        target = get_agent(wanted)
        if target and is_pull_agent(target) and target.get("status") in ONLINE_STATES:
            return out
        bus.publish(
            "task.reassign_fallback",
            f"主 Agent 指派给「{(target or {}).get('name') or wanted}」，但它不可用，改由其他 Agent 兜底",
            project_id=task.get("project_id"),
            task_id=task.get("id"),
            actor="Router",
            level="warn",
            payload={"wanted": wanted},
            # 同一任务、同一被点名者只播一次；否则每次调度 tick 都刷一条
            idempotency_key=f"reassign:{task.get('id')}:{wanted}",
        )
    return out


def is_pull_agent(agent: dict | None) -> bool:
    """是不是拉取型 Worker（只能自己 claim，平台不能 push）。"""
    return (agent or {}).get("kind", "").lower() == "remote"


def seed_default_agents() -> None:
    """首次启动时注册内置 Agent（幂等）。

    **现在不再种任何 Agent。** 平台把 Agent 的选择权完全交给用户：
    界面上「Agent 池 → 新增 Agent」添加，再指定其中一个作为主 Agent。

    为什么移除 Native Agent
    ----------------------
    它是平台唯一的本地执行器（http_probe / port_scan / report_writing 等）。
    保留它就等于「不管用户加没加 Agent，总有一个平台自带的在干活」，
    这与「只用用户自己的 Agent」这个诉求直接冲突 —— 用户无法确认
    任务究竟是自己的 Agent 干的，还是平台偷偷代劳的。

    代价必须说清：移除后 `report_writing`（汇总）等能力不再有内置执行者，
    所以**主 Agent 必须自己具备汇总能力**，或者用户添加的 Agent 里要有能汇总的。
    见 registry.META_CAPABILITIES 与 engine._dispatch 的主 Agent 优先逻辑。
    """
    return


# ---------------- 主 Agent ----------------
# 主 Agent 承接的「元任务」：汇总、输出、报告这类需要统筹全局的能力。
# 这些任务优先派给主 Agent，而不是随便哪个下属。
META_CAPABILITIES = frozenset({
    "report_writing", "report", "planning", "synthesize", "final_output",
})


def is_meta_task(task: dict) -> bool:
    """这个任务是不是「元任务」（该由主 Agent 统筹完成）。"""
    return str(task.get("capability") or "") in META_CAPABILITIES


def get_master() -> dict | None:
    """当前主 Agent。没有则返回 None。

    拉取型主 Agent 的 online 只是「agents 表里的旧值」：它靠 workers.last_heartbeat
    续命。这里同步一次，否则桥已经死了，界面仍会把一个离线主 Agent 当作可用，
    规划任务被派过去后只能等超时。
    """
    row = db.q1("SELECT * FROM agents WHERE role='master' LIMIT 1")
    if not row:
        return None
    agent = _row(row)
    _sync_pull_status([agent])
    return agent


def set_master(agent_id: str) -> tuple[bool, str, dict | None]:
    """把某个 Agent 设为主 Agent。返回 (是否成功, 原因, 新主 Agent)。

    原子切换：先把现有 master 降级成 worker，再把目标升为 master。
    两步必须在同一个事务里，否则中途失败会出现「零个主 Agent」或「两个主 Agent」。
    """
    agent = get_agent(agent_id)
    if not agent:
        return False, "Agent 不存在", None
    if (agent.get("role") or "worker") == "master":
        return True, "已经是主 Agent", agent
    # 能力边界提示：主 Agent 要读项目、拆解目标、按要求交 JSON 计划。
    # 只读终端（accept 不含 write/exec）也能当，但它的规划只能靠「看」——
    # 如果任务是「审查这个仓库的代码」这类需要翻文件的活，它反而会去 grep
    # 一堆源码当答案交回来，计划解析必失败（线上真实踩过：pi 当主 Agent 时
    # 交回的是 backend/ 目录列表）。这里不禁止，但把风险说清楚。
    warnings: list[str] = []
    accept = (agent.get("meta") or {}).get("accept") or []
    if accept and "read" in [str(a).lower() for a in accept] and not (
            {"write", "exec"} & {str(a).lower() for a in accept}):
        warnings.append(
            f"「{agent.get('name')}」是只读终端（accept={','.join(accept)}）："
            "它能做规划，但拆解需要翻文件的复杂目标时容易交回文件内容而不是 JSON 计划；"
            "复杂项目建议选带 write/exec 的终端当主 Agent"
        )
    # 拉取型 Worker 可以被指定为主 Agent：它通过 claim 领活，能力上没问题。
    # 但要在事件里说清楚，免得用户以为它变成了常驻调度器。
    with db.tx() as c:
        c.execute("UPDATE agents SET role='worker' WHERE role='master' AND id!=?", (agent_id,))
        c.execute("UPDATE agents SET role='master' WHERE id=?", (agent_id,))
        # 之前归属别的主 Agent 的下属，转归新主 Agent（否则切换后下属全都"无主"）
        c.execute("UPDATE agents SET parent_id=? WHERE role='worker' AND (parent_id='' OR parent_id!=?)",
                  (agent_id, agent_id))
    updated = get_agent(agent_id)
    bus.publish(
        "agent.master_changed",
        f"主 Agent 已切换为 {agent['name']}",
        actor="operator",
        level="warn" if warnings else "info",
        payload={"agent_id": agent_id, "agent_name": agent.get("name"),
                 "kind": agent.get("kind"), "warnings": warnings},
    )
    db.audit("operator", "agent.set_master", agent_id,
             {"name": agent.get("name"), "warnings": warnings})
    return True, ("; ".join(warnings) if warnings else "ok"), updated


def clear_master() -> dict | None:
    """摘下当前主 Agent（降级为 worker）。返回被降级的那个。"""
    master = get_master()
    if not master:
        return None
    with db.tx() as c:
        c.execute("UPDATE agents SET role='worker' WHERE id=?", (master["id"],))
        # 下属的归属一并清空：主 Agent 没了，归属信息就是悬空引用
        c.execute("UPDATE agents SET parent_id='' WHERE parent_id=?", (master["id"],))
    bus.publish(
        "agent.master_cleared",
        f"主 Agent 已取消：{master['name']}（降级为下属 Agent）",
        actor="operator",
        level="warn",
        payload={"agent_id": master["id"], "name": master.get("name")},
    )
    db.audit("operator", "agent.clear_master", master["id"], {"name": master.get("name")})
    return master


def workers_of(master_id: str) -> list[dict]:
    """主 Agent 的下属。parent_id 为空视为「公共下属」，任何主 Agent 都能用。"""
    rows = db.q(
        "SELECT * FROM agents WHERE role!='master' AND (parent_id=? OR parent_id='') "
        "ORDER BY registered_at ASC",
        (master_id,),
    )
    return [_row(r) for r in rows]


def launch_blocker() -> str:
    """项目启动前的门禁。返回空串表示可以启动，否则是给用户看的原因。

    为什么要卡这么死
    --------------
    移除内置 Native Agent 之后，平台不再自带任何执行器。没有 Agent 就启动项目，
    结果是一批节点全部卡在 Ready、120 秒后集体超时 —— 用户看到的是「平台坏了」，
    实际是「还没配 Agent」。与其让他等两分钟再猜，不如在入口直接说清楚。

    只拦「彻底没法跑」的情况：一个 Agent 都没有，或全部离线。
    主 Agent 没设**不拦** —— 因为普通任务靠下属也能跑完，只是最后汇总会卡住；
    那种情况在任务层给出针对性提示（见 engine._no_agent_reason）比在项目入口
    一票否决更有用。
    """
    agents = list_agents()
    if not agents:
        return ("还没有添加任何 Agent。请先在「Agent 池」添加一个 Agent，"
                "再把它设为主 Agent，然后启动项目。")
    online = [a for a in agents if a["status"] in ONLINE_STATES]
    if not online:
        return (f"当前 {len(agents)} 个 Agent 全部离线，没有可执行者。"
                f"请先让至少一个 Agent 上线（拉取型 Worker 请启动它的桥）。")
    return ""
