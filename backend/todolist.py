"""Todolist 视图：把项目的推进链显式化。

ARTEX 的做法
--------
planner 是事件驱动的（图一变就唤醒），但**每次唤醒是全新会话**。
串行利用链（发现注入点 → 拿凭据 → 横向 → 提权）如果一轮全派下去会乱套，
所以 ARTEX 让 planner 持有一份**按任务保留、跨唤醒共享的 todolist**：

- 每一步显式标注状态：已完成 / 进行中 / 待前置
- 每轮只派「前置步骤已完成、其依赖的 fact 已存在」的下一步
- 已完成的步骤标完成，不重复派

平台已有对应物（tasks + task_edges.depends_on），差别在**显式性**：
现在任务卡在 Blocked 时，看板只显示「Blocked」，说不出在等谁。

本模块提供的就是这份「显式的推进链」：
每个任务带上 **stage（阶段）/ state（状态）/ waiting_for（在等谁）**，
一眼看清项目走到哪、什么卡住了、还剩多少。
"""
from __future__ import annotations

from . import db

# 阶段：任务在推进链上的位置
STAGE_DONE = "done"            # 已完成
STAGE_ACTIVE = "active"        # 进行中 / 待派发
STAGE_WAITING = "waiting"      # 在等前置
STAGE_BLOCKED = "blocked"      # 结构性问题（等分支回传 / 无人可派）

# 状态归类
_ACTIVE_STATES = ("Assigned", "Running", "Reviewing", "Retrying")
_WAITING_STATES = ("Blocked", "Waiting Approval")


def _edges(project_id: str) -> dict[str, list[dict]]:
    """取项目的边：{task_id: [{depends_on, relation}]}。"""
    rows = db.q(
        "SELECT e.task_id, e.depends_on, e.relation FROM task_edges e "
        "JOIN tasks t ON t.id = e.task_id WHERE t.project_id=?",
        (project_id,),
    )
    out: dict[str, list[dict]] = {}
    for row in rows:
        out.setdefault(row["task_id"], []).append({
            "depends_on": row["depends_on"],
            "relation": row.get("relation") or "depends_on",
        })
    return out


def build(project_id: str) -> dict:
    """生成项目的 todolist 视图。"""
    tasks = db.q("SELECT * FROM tasks WHERE project_id=? ORDER BY created_at ASC", (project_id,))
    if not tasks:
        return {"items": [], "summary": {"total": 0, "done": 0, "active": 0, "waiting": 0, "blocked": 0}}
    edges = _edges(project_id)
    by_id = {t["id"]: t for t in tasks}

    items: list[dict] = []
    counts = {"done": 0, "active": 0, "waiting": 0, "blocked": 0}

    for task in tasks:
        deps = edges.get(task["id"], [])
        waiting_for: list[str] = []
        unmet: list[str] = []
        for edge in deps:
            parent = by_id.get(edge["depends_on"])
            if not parent:
                continue
            if parent["status"] != "Completed":
                unmet.append(parent["title"] or edge["depends_on"])
            # 血缘边（derived_from / yields）：说明「从哪来」，不算前置
            if edge["relation"] in ("derived_from", "yields", "proves"):
                waiting_for.append(f"{parent['title']}（{edge['relation']}）")

        status = task["status"]
        meta = db.jloads(task.get("meta"), {}) or {}
        # ⚠️ 顺序要紧：等分支回传（await_children）与等前置是**两种不同性质**的
        # 阻塞 —— 前者是「分支还没回来」，后者是「前置还没完成」。
        # 先判 _WAITING_STATES 会把前者吞掉，全标成 waiting，看不出区别。
        if status == "Completed":
            stage = STAGE_DONE
        elif meta.get("await_children"):
            stage = STAGE_BLOCKED
        elif status in _ACTIVE_STATES:
            stage = STAGE_ACTIVE
        elif status in _WAITING_STATES:
            stage = STAGE_WAITING
        else:
            stage = STAGE_ACTIVE
        counts[stage] = counts.get(stage, 0) + 1

        # 「在等谁」：优先用平台写的 blocked_reason，没有就按未完成前置现算
        reason = str(task.get("blocked_reason") or "").strip()
        if not reason and unmet:
            reason = f"等待前置完成：{'、'.join(unmet)}"
        if not reason and status == "Waiting Approval":
            reason = "等待人工审批"
        if not reason and meta.get("await_children"):
            reason = "等待分支回传"
        if not reason and meta.get("no_agent"):
            # no_agent 是**布尔标记**（engine._dispatch 里写的就是 True），不是文案。
            # 早先这里写成 str(meta.get("no_agent") or "")[:120]，于是「资产与推进」
            # 卡片上直接渲染出一列 "True" —— 用户完全看不出在等什么。
            # 真正的原因在 tasks.error（等待分支写进去的就是那句人话）。
            reason = str(task.get("error") or "").strip()[:120] or "没有可派发的 Agent"

        items.append({
            "id": task["id"],
            "title": task["title"],
            "status": status,
            "stage": stage,
            "capability": task.get("capability"),
            "agent_id": task.get("agent_id") or "",
            "waiting_for": waiting_for,
            "unmet_deps": unmet,
            "blocked_reason": reason,
            "relations": [
                {"depends_on": e["depends_on"], "relation": e["relation"]}
                for e in deps
            ],
            "updated_at": task.get("updated_at") or "",
        })

    total = len(items)
    done = counts.get(STAGE_DONE, 0)
    return {
        "items": items,
        "summary": {
            "total": total,
            "done": done,
            "active": counts.get(STAGE_ACTIVE, 0),
            "waiting": counts.get(STAGE_WAITING, 0),
            "blocked": counts.get(STAGE_BLOCKED, 0),
            "progress": round(done / total, 4) if total else 0.0,
        },
    }


def next_actions(project_id: str, limit: int = 5) -> list[dict]:
    """当前「应该在做」的下一步。

    对应 ARTEX 的「每轮只派前置已满足的下一步」：
    列出所有前置都满足、且还没被领走（Ready）的任务。
    """
    view = build(project_id)
    out = []
    for item in view["items"]:
        if item["status"] != "Ready":
            continue
        if item["unmet_deps"]:
            continue
        out.append(item)
        if len(out) >= max(1, int(limit or 5)):
            break
    return out
