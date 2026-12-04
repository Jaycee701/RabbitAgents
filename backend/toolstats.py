"""MCP / 工具调用聚合统计（对应优化建议 #2）。

数据源：executions.steps —— bridge_agent.py 把各家 CLI 的事件流压成
``{"i": seq, "t": "tool", "name": <工具名>, ...}`` 的步骤序列。

**为什么没有成功率 / 平均耗时**（别指望从空气里变出数据）：
- steps 里除 codex 的 ``exit_code`` 外没有统一的成功标记，claude/gemini/dsh
  的 tool 步骤都不带 ok/error 字段；执行整体的 status 不能代表单次工具调用。
- steps 的步骤不带单步时间戳，executions.latency_ms 是整次执行耗时，
  摊到每个工具上是编造。
所以这两项返回 None，并在 ``fields`` 里说明哪些字段可信 —— 宁可少给，
也不要给一个看着精致却站不住脚的数字。真要补，得先让 bridge_agent
在 tool 步骤里写 ``ok`` / ``ms`` 两个字段（属于后续改造，不在本次范围）。
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any

from . import db


def aggregate(project_id: str = "", limit: int = 1000) -> dict[str, Any]:
    """按工具名聚合调用次数。project_id 为空时统计全项目。"""
    sql = ("SELECT e.id AS execution_id, e.project_id, e.agent_id, e.status, e.steps, "
           "a.name AS agent_name "
           "FROM executions e LEFT JOIN agents a ON a.id = e.agent_id ")
    params: list[Any] = []
    if project_id:
        sql += "WHERE e.project_id=? "
        params.append(project_id)
    sql += "ORDER BY e.started_at DESC LIMIT ?"
    params.append(max(1, int(limit or 1000)))

    counts: dict[str, int] = defaultdict(int)
    agents: dict[str, set[str]] = defaultdict(set)
    executions: dict[str, set[str]] = defaultdict(set)
    with_exit_code: dict[str, int] = defaultdict(int)
    failed_exit: dict[str, int] = defaultdict(int)

    for row in db.q(sql, tuple(params)):
        steps = db.jloads(row.get("steps"), None)
        if not isinstance(steps, list):
            continue
        agent = row.get("agent_name") or row.get("agent_id") or ""
        for step in steps:
            if not isinstance(step, dict) or step.get("t") != "tool":
                continue
            name = str(step.get("name") or "").strip() or "?"
            counts[name] += 1
            if agent:
                agents[name].add(agent)
            executions[name].add(row["execution_id"])
            if "exit_code" in step:
                with_exit_code[name] += 1
                try:
                    if int(step.get("exit_code") or 0) != 0:
                        failed_exit[name] += 1
                except (TypeError, ValueError):
                    pass

    tools = []
    for name in sorted(counts, key=lambda k: (-counts[k], k)):
        # 只有 codex 的 exit_code 可判成败；其余工具没有信号，fail_rate 给 None。
        known = with_exit_code[name]
        fail_rate = None
        if known:
            fail_rate = round(failed_exit[name] / known, 4)
        tools.append({
            "name": name,
            "calls": counts[name],
            "agents": len(agents[name]),
            "executions": len(executions[name]),
            "fail_rate": fail_rate,
            "fail_samples": known,          # 有多少次调用带明确成败信号
            "avg_ms": None,                 # steps 无单步耗时，见模块说明
        })
    return {
        "tools": tools,
        "total_calls": sum(counts.values()),
        "tool_kinds": len(counts),
        "fields": {
            "calls": "可信：steps 里 t=tool 的步骤数",
            "fail_rate": "仅 codex exit_code 可得；其余为 null（steps 无统一成败标记）",
            "avg_ms": "恒为 null：steps 无单步时间戳，executions.latency_ms 是整次执行耗时",
        },
    }
