"""质量指标聚合：把散在各张表里的原始数据汇成一把可比较的尺子。

口径写死在这里，避免每个页面各算一套
------------------------------------
success_rate      全部执行中 Succeeded 占比
first_pass_rate   attempt=1 的执行中 Succeeded 占比（首次通过率）
avg_attempts      tasks.attempts 均值，返工轮次的近似
replan_events     events.type='task.replanning' 的条数
cost_per_task     llm_usage.cost_usd 合计 / 有记账的不同 task_id 数
routing           按 agent_id 聚合执行数与成功率，附 agent_metrics 历史成功率
context           executions.meta 里 context_truncated / prompt_clipped 的条数与压缩量
evidence_coverage steps 非空占比 + 有 traffic_log 留痕的执行占比

只读、零 schema 改动：老库缺列 / 无数据一律返回 0 或空数组，
控制台不该因为「还没跑过项目」就 500。新增字段只从已有表读取，
写入侧由 engine 落 executions.meta（见 context_meta）。
"""
from __future__ import annotations

from typing import Any

from . import db

# 桥回报 data 里与上下文/命令行压缩有关的字段，白名单式提取，
# 不把 argv_tail、stderr_tail 这类诊断噪声塞进执行元数据。
_CONTEXT_KEYS = (
    "context_truncated",
    "context_chars_original",
    "context_chars_final",
    "prompt_clipped",
    "prompt_chars_original",
    "prompt_chars_final",
)

# 上下文统计只回看最近这么多条执行：老库可能积累了上万条，
# 每次打开控制台全表扫一遍只为算个截断率不划算。
_CONTEXT_SAMPLE = 2000


def _rows(sql: str, params: tuple = ()) -> list[dict]:
    """查询容错：老库缺迁移列时返回空，而不是让整个控制台 500。"""
    try:
        return db.q(sql, params)
    except Exception:  # noqa: BLE001 - 指标是旁路，不能拖垮主流程
        return []


def _num(row: dict | None, key: str) -> float:
    if not row:
        return 0.0
    try:
        return float(row.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def context_meta(data: dict | None) -> dict:
    """从桥回报的 `result.data` 里挑出要落 executions.meta 的压缩统计。

    桥侧已有 `prompt_clipped` 标记（命令行超长时压缩），但过去只随回报
    走、没落库，所以事后完全无法回答「有多少任务被砍过上下文」。
    """
    data = data or {}
    return {k: data[k] for k in _CONTEXT_KEYS if k in data}


def _where(project_id: str) -> tuple[str, tuple]:
    return (" WHERE project_id=?", (project_id,)) if project_id else ("", ())


def quality(project_id: str = "") -> dict:
    """汇总质量基线。project_id 为空表示全局。"""
    w, p = _where(project_id)

    exec_rows = _rows(f"SELECT status, COUNT(*) AS n FROM executions{w} GROUP BY status", p)
    by_status = {str(r.get("status") or ""): int(_num(r, "n")) for r in exec_rows}
    total_exec = sum(by_status.values())
    ok_exec = by_status.get("Succeeded", 0)

    first = _rows(
        f"SELECT COUNT(*) AS n, "
        f"SUM(CASE WHEN status='Succeeded' THEN 1 ELSE 0 END) AS ok "
        f"FROM executions{w}{' AND' if w else ' WHERE'} attempt=1",
        p,
    )
    first_total = int(_num(first[0] if first else None, "n"))
    first_ok = int(_num(first[0] if first else None, "ok"))

    tasks = _rows(f"SELECT COUNT(*) AS n, AVG(attempts) AS a FROM tasks{w}", p)
    task_count = int(_num(tasks[0] if tasks else None, "n"))
    avg_attempts = round(_num(tasks[0] if tasks else None, "a"), 3)

    replan = _rows(
        f"SELECT COUNT(*) AS n FROM events{w}{' AND' if w else ' WHERE'} type='task.replanning'",
        p,
    )
    replan_events = int(_num(replan[0] if replan else None, "n"))

    usage = _rows(
        f"SELECT COALESCE(SUM(cost_usd),0) AS cost, "
        f"COALESCE(SUM(total_tokens),0) AS tokens, "
        f"COUNT(DISTINCT task_id) AS n_tasks FROM llm_usage{w}",
        p,
    )
    u = usage[0] if usage else {}
    cost_usd = round(_num(u, "cost"), 6)
    total_tokens = int(_num(u, "tokens"))
    billed_tasks = int(_num(u, "n_tasks"))
    cost_per_task = round(cost_usd / billed_tasks, 6) if billed_tasks else 0.0

    hist_map = {
        str(h.get("agent_id") or ""): round(_num(h, "sr"), 4)
        for h in _rows(
            "SELECT agent_id, CASE WHEN total > 0 THEN CAST(success AS REAL) / total ELSE 0.0 END AS sr "
            "FROM agent_metrics"
        )
    }
    routing = []
    for r in _rows(
        f"SELECT agent_id, COUNT(*) AS n, "
        f"SUM(CASE WHEN status='Succeeded' THEN 1 ELSE 0 END) AS ok "
        f"FROM executions{w} GROUP BY agent_id ORDER BY n DESC",
        p,
    ):
        n = int(_num(r, "n"))
        ok = int(_num(r, "ok"))
        aid = str(r.get("agent_id") or "")
        routing.append({
            "agent_id": aid,
            "executions": n,
            "succeeded": ok,
            "success_rate": round(ok / n, 4) if n else 0.0,
            "historic_success_rate": hist_map.get(aid, 0.0),
        })

    # 截断率：只回看最近一批执行，逐条解析 meta。
    sample = _rows(
        f"SELECT meta FROM executions{w} ORDER BY started_at DESC LIMIT {_CONTEXT_SAMPLE}",
        p,
    )
    clipped = 0
    argv_clipped = 0
    dropped_chars = 0
    for row in sample:
        meta = db.jloads(row.get("meta"), {}) or {}
        if meta.get("context_truncated"):
            clipped += 1
            dropped_chars += max(
                0,
                int(meta.get("context_chars_original") or 0)
                - int(meta.get("context_chars_final") or 0),
            )
        if meta.get("prompt_clipped"):
            argv_clipped += 1
            dropped_chars += max(
                0,
                int(meta.get("prompt_chars_original") or 0)
                - int(meta.get("prompt_chars_final") or 0),
            )
    sampled = len(sample)

    evidence = _rows(
        f"SELECT COUNT(*) AS n, "
        f"SUM(CASE WHEN steps IS NOT NULL AND steps!='' THEN 1 ELSE 0 END) AS s "
        f"FROM executions{w}",
        p,
    )
    ev = evidence[0] if evidence else {}
    steps_covered = int(_num(ev, "s"))
    traffic = _rows(
        f"SELECT COUNT(DISTINCT execution_id) AS n FROM traffic_log{w}"
        f"{' AND' if w else ' WHERE'} execution_id!=''",
        p,
    )
    traffic_covered = int(_num(traffic[0] if traffic else None, "n"))

    return {
        "scope": project_id or "all",
        "executions": {
            "total": total_exec,
            "succeeded": ok_exec,
            "failed": by_status.get("Failed", 0),
            "success_rate": round(ok_exec / total_exec, 4) if total_exec else 0.0,
            "first_pass_total": first_total,
            "first_pass_succeeded": first_ok,
            "first_pass_rate": round(first_ok / first_total, 4) if first_total else 0.0,
        },
        "planning": {
            "tasks": task_count,
            "avg_attempts": avg_attempts,
            "replan_events": replan_events,
        },
        "cost": {
            "usd": cost_usd,
            "total_tokens": total_tokens,
            "billed_tasks": billed_tasks,
            "usd_per_task": cost_per_task,
        },
        "routing": routing,
        "context": {
            "sampled_executions": sampled,
            "context_truncated": clipped,
            "argv_truncated": argv_clipped,
            "truncated_rate": round((clipped + argv_clipped) / sampled, 4) if sampled else 0.0,
            "dropped_chars": dropped_chars,
        },
        "evidence": {
            "with_steps": steps_covered,
            "with_traffic": traffic_covered,
            "steps_rate": round(steps_covered / total_exec, 4) if total_exec else 0.0,
            "traffic_rate": round(traffic_covered / total_exec, 4) if total_exec else 0.0,
        },
    }


def evidence_refs_for_task(task_id: str, limit: int = 10) -> list[dict]:
    """一条任务对应的流量留痕引用，供报告挂 evidence_refs。

    只回 id / tool / method / url / status 这类索引信息，**不含原始报文**：
    findings.has_evidence 只认 request/response/raw/poc/command，
    这里挂的是「去哪儿查证据」，不能让高危 finding 因此被误判成已验证。
    """
    if not task_id:
        return []
    rows = _rows(
        "SELECT id, tool, method, url, status FROM traffic_log "
        "WHERE task_id=? ORDER BY id DESC LIMIT ?",
        (task_id, max(1, min(limit, 50))),
    )
    return [{
        "type": "traffic",
        "id": str(r.get("id") or ""),
        "tool": str(r.get("tool") or ""),
        "method": str(r.get("method") or ""),
        "url": str(r.get("url") or ""),
        "status": int(_num(r, "status")),
    } for r in rows]


def trace(execution_id: str) -> dict:
    """一次执行的完整证据链：过程步骤 + 流量留痕 + 上下文压缩记录。

    traffic_log 只有 (project_id, id) / (task_id) 索引，没有 execution_id 索引。
    这里先按 task_id 走索引取回，再在内存里标出哪些属于本次执行 —— 不改 schema，
    也避免为了一个只读接口全表扫。
    """
    empty = {
        "found": False, "execution_id": execution_id, "task_id": "", "project_id": "",
        "steps": [], "traffic": [], "evidence_refs": [], "context": {},
    }
    if not execution_id:
        return empty
    rows = _rows("SELECT * FROM executions WHERE id=?", (execution_id,))
    if not rows:
        return empty
    ex = rows[0]
    task_id = str(ex.get("task_id") or "")
    steps = db.jloads(ex.get("steps"), []) or []
    if not isinstance(steps, list):
        steps = []
    meta = db.jloads(ex.get("meta"), {}) or {}
    context = {k: meta[k] for k in _CONTEXT_KEYS if k in meta}

    traffic_rows = _rows(
        "SELECT id, tool, method, url, status, latency_ms, created_at, execution_id "
        "FROM traffic_log WHERE task_id=? ORDER BY id",
        (task_id,),
    )
    traffic = []
    refs: list[dict[str, Any]] = []
    for r in traffic_rows:
        item = {
            "id": str(r.get("id") or ""),
            "tool": str(r.get("tool") or ""),
            "method": str(r.get("method") or ""),
            "url": str(r.get("url") or ""),
            "status": int(_num(r, "status")),
            "latency_ms": int(_num(r, "latency_ms")),
            "created_at": str(r.get("created_at") or ""),
            "execution_match": str(r.get("execution_id") or "") == execution_id,
        }
        traffic.append(item)
        refs.append({"type": "traffic", **{k: item[k] for k in ("id", "tool", "method", "url", "status")}})
    for step in steps:
        if isinstance(step, dict) and step.get("t") == "tool":
            refs.append({
                "type": "step",
                "i": step.get("i"),
                "tool": str(step.get("name") or ""),
            })

    return {
        "found": True,
        "execution_id": execution_id,
        "task_id": task_id,
        "project_id": str(ex.get("project_id") or ""),
        "status": str(ex.get("status") or ""),
        "attempt": int(_num(ex, "attempt")),
        "steps": steps,
        "traffic": traffic,
        "evidence_refs": refs[:100],
        "context": context,
    }
