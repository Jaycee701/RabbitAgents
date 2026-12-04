"""Agent 集合会话（对话化视图）。

把「主 Agent 分配 → 子 Agent 收到 → 子 Agent 回话」三类已有数据，
按时间轴合并成一条可读的对话流。

**这不是真的 agent 互聊记录**：平台里 agent 之间不发消息，主 Agent 的分配是
拆任务写 tasks 表，子 Agent 是 pull 领取，回话是写 executions.output。
所以这里做的是「执行日志的对话化重组」——视觉上像群聊，数据是真实执行记录。

消息结构统一为：
  {kind, at, actor, actor_id, title, body, task_id, execution_id, status, level, meta}
  kind: assign(主Agent分配) / inbox(子Agent收到) / reply(子Agent返回) / note(系统事件)

一期范围：不采集中断的 prompt 原文（桥层 build_prompt 现算现用、不落库）。
"inbox" 用 tasks 的 objective/deliverable/acceptance/constraints 组装最接近的
「这活要干什么、交什么、怎么算完成」——二期再补桥层 prompt 落库升级为原文。
"""
from __future__ import annotations

from typing import Any

from . import db

# 进入对话流的事件类型。只取「有人说了话」的，纯系统噪音不进。
_EVENT_KINDS: dict[str, str] = {
    # 平台把拆解任务下发给主 Agent —— 会话的起点。
    # 不加这条，对话直接从「主 Agent 分工」开始，没人交代这活是谁派的。
    "plan.queued": "dispatch",
    # 主 Agent 分工：plan.assignment 的 message 就是「为什么派给这个 agent」的原文，
    # 是这批数据里最接近「主 Agent 说话」的一条，必须进。
    "plan.analysis": "assign",
    "plan.created": "assign",
    "plan.assignment": "assign",
    "plan.ready": "assign",
    "task.assigned": "assign",
    # 子 Agent 领取任务 = 它「收到活」的真实信号（pull 模式下没有别的收件事件）
    "task.claimed": "inbox",
    "task.completed": "reply",
    "task.failed": "reply",
    "task.waiting_approval": "note",
    "task.blocked": "note",
    "task.retrying": "note",
}


def _clip(value: Any, limit: int = 12000) -> str:
    s = str(value or "")
    return s if len(s) <= limit else s[:limit] + "\n…（已截断，完整内容见执行详情）"


def _envelope(**kw: Any) -> dict[str, Any]:
    base = {
        "kind": "note", "at": "", "actor": "", "actor_id": "",
        "title": "", "body": "", "task_id": "", "task_title": "",
        "execution_id": "", "status": "", "level": "info", "meta": {},
    }
    base.update(kw)
    return base


def build(project_id: str, limit: int = 200) -> dict[str, Any]:
    """返回一条按时间升序排列的对话流。项目不存在返回空流。

    每条消息带 task_title：前端按任务把「分工→收到→返回」聚成一条线程，
    而不是把所有消息平铺成左右两列（1 条分发 vs N 条回执必然失衡）。
    """
    project = db.q1("SELECT id, name FROM projects WHERE id=?", (project_id,))
    if not project:
        return {"project_id": project_id, "messages": [], "count": 0, "project": None}

    # 任务标题先取出来：事件转消息时就要用它填 task_title。
    tasks = db.q(
        "SELECT id, title, description, objective, deliverable, acceptance, "
        "constraints, agent_id, status, created_at, updated_at "
        "FROM tasks WHERE project_id=? ORDER BY created_at ASC LIMIT ?",
        (project_id, max(1, int(limit or 200))),
    )
    # 主 Agent 是**某个具体 agent 在担任**，不是抽象角色 —— 只写「主 Agent」
    # 等于没说是谁在下发任务。优先取当时的 plan.queued.agent_name（历史准确），
    # 拿不到再退到当前 role=master 的 agent。
    master_id = ""
    master_name = ""
    q = db.q1(
        "SELECT payload FROM events WHERE project_id=? AND type='plan.queued' "
        "ORDER BY id DESC LIMIT 1",
        (project_id,),
    )
    if q:
        pl = db.jloads(q.get("payload"), {}) or {}
        master_id = str(pl.get("agent_id") or "")
        master_name = str(pl.get("agent_name") or "")
    if not master_name:
        m = db.q1("SELECT id, name FROM agents WHERE role='master' LIMIT 1")
        if m:
            master_id = master_id or str(m.get("id") or "")
            master_name = str(m.get("name") or "")

    task_rows = {str(t["id"]): t for t in tasks}
    title_of = {tid: str(t.get("title") or "") for tid, t in task_rows.items()}

    # 1) 事件 → assign / reply / note
    messages: list[dict[str, Any]] = []
    rows = db.q(
        "SELECT id, ts, type, actor, level, message, payload, task_id "
        "FROM events WHERE project_id=? AND type IN (%s) ORDER BY id ASC LIMIT ?"
        % ",".join("?" * len(_EVENT_KINDS)),
        (project_id, *_EVENT_KINDS.keys(), max(1, int(limit or 200))),
    )
    exec_cache: dict[str, dict] = {}
    for e in rows:
        etype = str(e.get("type") or "")
        payload = db.jloads(e.get("payload"), {}) or {}
        _tid = str(e.get("task_id") or "")
        msg = _envelope(
            kind=_EVENT_KINDS.get(etype, "note"),
            at=e.get("ts") or "",
            actor=e.get("actor") or "system",
            task_id=_tid,
            task_title=title_of.get(_tid, ""),
            status="failed" if etype == "task.failed" else "",
            level=e.get("level") or "info",
            meta={"event_type": etype},
        )

        if etype == "plan.queued":
            # 平台身份下发：actor 固定成 RabbitAgents（事件里记的是平台角色名
            # "Rabbit Master"，对用户来说就是"这个平台把活派出去了"）。
            target = str(payload.get("agent_name") or "主 Agent")
            round_no = str(payload.get("round") or "").strip()
            msg["kind"] = "dispatch"
            msg["actor"] = "RabbitAgents"
            msg["actor_id"] = ""
            msg["task_id"] = ""          # 属于项目级开场，不归任何任务线程
            msg["task_title"] = ""
            msg["title"] = "下发任务" + (f" · 第 {round_no} 轮" if round_no and round_no != "1" else "")
            msg["body"] = str(e.get("message") or f"已把拆解任务交给主 Agent「{target}」，等待它领取")

        if etype == "plan.assignment":
            # 主 Agent 的分工说明原文：message 里是「任务→Agent —— 为什么这么派」
            msg["title"] = "分工 · " + str(payload.get("title") or "")
            # 分派时目标任务可能还没建（或已删除），payload.title 才是可靠的任务名
            msg["task_title"] = msg["task_title"] or str(payload.get("title") or "")
            msg["body"] = _clip(e.get("message") or "")
            msg["actor_id"] = str((payload.get("assigned") or {}).get("agent_id") or "") if isinstance(payload.get("assigned"), dict) else ""
            reason = payload.get("match_reason")
            msg["meta"]["match_reason"] = _clip(reason) if reason else ""

        elif etype == "plan.created":
            msg["title"] = "计划已生成"
            msg["body"] = _clip(e.get("message") or "")
            msg["meta"]["summary"] = payload.get("summary") or ""

        elif etype == "plan.analysis":
            msg["title"] = "主 Agent 分析目标"
            msg["body"] = _clip(payload.get("analysis") or e.get("message") or "")
            msg["meta"]["goal_analysis"] = _clip(payload.get("goal_analysis") or "")

        elif etype == "task.claimed":
            # Agent 来领活：这就是它「收到任务」的时刻。
            # 二期：优先显示桥回报落库的 prompt 原文（脱敏后），没有再回退到
            # 「领取任务」一句话 —— 老执行/老桥没有 prompt，别显示空白。
            eid = str(payload.get("execution_id") or "")
            prompt_text = ""
            if eid:
                ex = db.q1("SELECT prompt FROM executions WHERE id=?", (eid,)) or {}
                prompt_text = str(ex.get("prompt") or "")
            msg["title"] = "收到任务 · 完整 prompt" if prompt_text else "领取任务"
            msg["body"] = _clip(prompt_text) if prompt_text else _clip(e.get("message") or "")
            msg["actor_id"] = str(payload.get("worker_id") or "")
            msg["execution_id"] = eid
            msg["meta"]["attempt"] = payload.get("attempt")
            msg["meta"]["prompt_source"] = "bridge_prompt_sent" if prompt_text else "claim_event"

        elif etype == "plan.ready":
            # 主 Agent 的分工摘要：steps 数量 + 指派名单
            bits = []
            if payload.get("steps") is not None:
                bits.append(f"拆出 {payload['steps']} 个任务")
            if payload.get("assigned"):
                bits.append("指派给 " + "、".join(str(x) for x in payload["assigned"][:8]))
            msg["title"] = "主 Agent 完成规划"
            msg["body"] = _clip(e.get("message") or "  ·  ".join(bits))
            msg["meta"]["plan_summary"] = payload.get("summary") or ""

        elif etype == "task.assigned":
            msg["title"] = "派发任务"
            msg["body"] = _clip(e.get("message") or "")
            msg["actor_id"] = str(payload.get("agent_id") or "")
            msg["execution_id"] = str(payload.get("execution_id") or "")
            msg["meta"]["score"] = payload.get("score")

        elif etype in ("task.completed", "task.failed"):
            eid = str(payload.get("execution_id") or "")
            ex = exec_cache.get(eid)
            if ex is None and eid:
                ex = db.q1(
                    "SELECT id, agent_id, status, output, error, latency_ms, finished_at "
                    "FROM executions WHERE id=?", (eid,),
                ) or {}
                exec_cache[eid] = ex
            if ex is None:      # eid 为空（老事件没带 execution_id）时也要归一
                ex = {}
            # 关键：把之前被事件摘要吞掉的 output 正文放出来
            body = str(ex.get("output") or "").strip() if ex else ""
            if not body and ex:
                body = str(ex.get("error") or "").strip()
            msg["title"] = str(e.get("message") or ("完成" if etype == "task.completed" else "失败"))
            msg["body"] = _clip(body) if body else _clip(e.get("message") or "")
            msg["execution_id"] = eid
            msg["actor_id"] = str(ex.get("agent_id") or "") if ex else ""
            msg["status"] = "failed" if etype == "task.failed" else "ok"
            msg["at"] = str(ex.get("finished_at") or e.get("ts") or "")
            msg["meta"]["latency_ms"] = ex.get("latency_ms") if ex else None
            review = payload.get("review") or {}
            if review:
                msg["meta"]["review"] = {
                    "passed": review.get("passed"),
                    "score": review.get("score"),
                    "issues": review.get("issues") or [],
                }
        else:
            msg["title"] = str(e.get("message") or etype)

        messages.append(msg)

    # 2) 子 Agent 收到的任务内容 → inbox 消息
    # 用 task.assigned 事件的 execution_id 定位到具体执行，尽量一一对应。
    for m in list(messages):
        if m["kind"] != "assign" or m["meta"].get("event_type") != "task.assigned":
            continue
        t = task_rows.get(m["task_id"])
        if not t:
            continue
        parts: list[str] = []
        if t.get("objective"):
            parts.append("**目标**：" + str(t["objective"]))
        if t.get("description"):
            parts.append("**描述**：" + str(t["description"]))
        if t.get("deliverable"):
            parts.append("**交付物**：" + str(t["deliverable"]))
        if t.get("acceptance"):
            parts.append("**验收标准**：" + str(t["acceptance"]))
        constraints = db.jloads(t.get("constraints"), []) or []
        if isinstance(constraints, list) and constraints:
            parts.append("**约束**：" + "；".join(str(c) for c in constraints[:8]))
        if not parts:
            parts.append("（任务未填写结构化输入，仅收到标题：" + str(t.get("title") or "") + "）")
        inbox = _envelope(
            kind="inbox", at=m["at"], actor=m.get("actor") or "Orchestrator",
            actor_id=m["actor_id"], title="收到任务 · " + str(t.get("title") or ""),
            body=_clip("\n\n".join(parts)), task_id=m["task_id"],
            task_title=str(t.get("title") or m.get("task_title") or ""),
            execution_id=m["execution_id"], status=m["status"],
            meta={"phase": "inbox", "note": "一期：结构化契约；二期升级为完整 prompt 原文"},
        )
        messages.append(inbox)

    # 3) 兜底：有 output 但从没发过 task.completed 事件的执行（老数据/事件丢失）
    seen_exec = {m["execution_id"] for m in messages if m["execution_id"]}
    seen_inbox_exec = {m["execution_id"] for m in messages if m["kind"] == "inbox" and m["execution_id"]}
    orphan = db.q(
        "SELECT e.id, e.task_id, e.agent_id, e.status, e.output, e.error, e.finished_at, e.started_at, e.prompt, "
        "t.title AS task_title FROM executions e LEFT JOIN tasks t ON t.id=e.task_id "
        "WHERE e.project_id=? AND e.status IN ('Succeeded','Failed') AND (e.output!='' OR e.prompt IS NOT NULL) "
        "ORDER BY e.started_at ASC LIMIT ?",
        (project_id, max(1, int(limit or 200))),
    )
    for ex in orphan:
        eid = str(ex["id"])
        agent = db.q1("SELECT name FROM agents WHERE id=?", (ex["agent_id"],)) or {}
        agent_name = agent.get("name") or str(ex["agent_id"] or "")
        # 二期：有 prompt 但没 inbox 消息的执行，补一条「收到」，让对话成对。
        prompt_text = str(ex.get("prompt") or "")
        if prompt_text and eid not in seen_inbox_exec:
            messages.append(_envelope(
                kind="inbox", at=str(ex.get("started_at") or ""),
                actor=agent_name, actor_id=str(ex["agent_id"] or ""),
                title="收到任务 · 完整 prompt", body=_clip(prompt_text),
                task_id=str(ex.get("task_id") or ""),
                task_title=str(ex.get("task_title") or ""),
                execution_id=eid,
                meta={"phase": "inbox", "prompt_source": "bridge_prompt_sent", "recovered": True},
            ))
        if eid in seen_exec or not (ex.get("output") or ex.get("error")):
            continue
        messages.append(_envelope(
            kind="reply", at=str(ex.get("finished_at") or ""),
            actor=agent_name, actor_id=str(ex["agent_id"] or ""),
            title="返回 · " + str(ex.get("task_title") or ex["task_id"] or ""),
            body=_clip(ex.get("output") or ex.get("error") or ""),
            task_id=str(ex.get("task_id") or ""),
            task_title=str(ex.get("task_title") or ""),
            execution_id=eid,
            status="ok" if ex["status"] == "Succeeded" else "failed",
            meta={"phase": "reply", "recovered": True},
        ))

    messages.sort(key=lambda m: (m.get("at") or "", m.get("kind") == "assign"))
    counts: dict[str, int] = {}
    for m in messages:
        counts[m["kind"]] = counts.get(m["kind"], 0) + 1
    # 主 Agent 的每条分工消息都标上真实身份，前端据此显示「主 Agent（xxx）」+ 对应 logo
    for m in messages:
        if m.get("kind") == "assign":
            m["is_master"] = True
            if master_name:
                m["master_name"] = master_name
            if master_id:
                m["actor_id"] = m.get("actor_id") or master_id

    return {
        "project_id": project_id,
        "project": project.get("name") or project_id,
        "master_agent_id": master_id,
        "master_agent_name": master_name,
        "messages": messages,
        "count": len(messages),
        "counts": counts,
        "note": "对话流由执行日志重组；inbox 为一期结构化契约，完整 prompt 原文待二期桥层采集",
    }
