"""Bridge / Worker 健康仪表板数据（优化建议 #9）。

每个 bridge 展示：状态、距上次心跳秒数、在飞任务数、累计调用次数与成功率、
最近一次错误。数据源全是现有表，不新增采集链路。

**关于"延迟"**：workers 表只有 last_heartbeat（心跳时间戳），没有请求往返耗时。
所以这里给的是「心跳新鲜度」（距上次心跳多少秒）——这是真实可测的健康信号，
不是编造的 RTT。要精确延迟得改心跳协议带 timestamp 回显，属后续改造。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from . import db


def _age_seconds(ts: str | None) -> int | None:
    if not ts:
        return None
    try:
        last = datetime.fromisoformat(str(ts))
        return max(0, int((datetime.now().astimezone() - last).total_seconds()))
    except (ValueError, TypeError):
        return None


def collect() -> dict[str, Any]:
    rows = db.q(
        "SELECT w.id, w.name, w.endpoint, w.kind, w.status, w.last_heartbeat, "
        "w.inflight, w.capabilities, a.name AS agent_name "
        "FROM workers w LEFT JOIN agents a ON a.id=w.id "
        "ORDER BY w.status, w.name"
    )
    # 按 agent_id 聚合执行统计（调用次数/成功/最近错误）
    exec_stats: dict[str, dict[str, Any]] = {}
    for r in db.q(
        "SELECT agent_id, COUNT(*) AS n, "
        "SUM(CASE WHEN status='Succeeded' THEN 1 ELSE 0 END) AS ok, "
        "MAX(started_at) AS last_at "
        "FROM executions GROUP BY agent_id"
    ):
        exec_stats[str(r["agent_id"] or "")] = {
            "calls": int(r["n"] or 0), "ok": int(r["ok"] or 0), "last_at": r["last_at"],
        }

    bridges = []
    for w in rows:
        wid = str(w["id"])
        st = exec_stats.get(wid, {"calls": 0, "ok": 0, "last_at": None})
        err = db.q1(
            "SELECT error, started_at FROM executions WHERE agent_id=? AND error!='' "
            "ORDER BY started_at DESC LIMIT 1", (wid,),
        )
        age = _age_seconds(w.get("last_heartbeat"))
        bridges.append({
            "id": wid,
            "name": w.get("agent_name") or w.get("name") or wid,
            "endpoint": w.get("endpoint") or "",
            "kind": w.get("kind") or "",
            "status": w.get("status") or "offline",
            "heartbeat_age_s": age,
            "inflight": int(w.get("inflight") or 0),
            "calls": st["calls"],
            "success_rate": round(st["ok"] / st["calls"], 4) if st["calls"] else None,
            "last_error": {
                "message": str(err["error"])[:300],
                "at": err["started_at"],
            } if err else None,
        })

    online = sum(1 for b in bridges if b["status"] == "online")
    return {
        "bridges": bridges,
        "total": len(bridges),
        "online": online,
        "offline": len(bridges) - online,
        "fields": {
            "heartbeat_age_s": "可信：距上次心跳的秒数（健康新鲜度，非网络 RTT）",
            "success_rate": "来自 executions.status=Succeeded 占比；无执行记录为 null",
            "latency_ms": "未提供：心跳协议不含往返时间戳，无法测真实 RTT",
        },
    }
