"""主 Agent 编排会话（steer）：在项目里给人一个能引导主 Agent 的入口。

主 Agent chat 交互
------------------
ARTEX 的「主 Agent · 编排会话」允许操作员在运行中给主 Agent 发消息、
改变探索方向，左侧同时列出 Planner 与 Workers 的会话。
本平台过去只有 `POST /api/tasks/{id}/message`（写 `meta.notes`），
而全项目没有任何地方读 notes —— 留言等于扔进黑洞，
`docs/vibex-borrow-assessment.md` §3.3 也把 steer 标成「真实差距」。

设计约定（不改架构，复用既有链路）
--------------------------------
- 一条引导 = 一条挂在当前项目、预指派主 Agent 的 Ready 任务；
  桥 claim → 外部 CLI 出回复 → report → 平台照常落 `tasks.output`。
  审计、用量、执行过程、证据链全部走原有轨道，平台不新增 LLM 直连。
- 拉取型（remote）主 Agent：任务标 `steer_skip_push`，engine 推模式跳过，
  只让主 Agent 的桥领；http 型主 Agent 仍走推模式（它没有桥可领）。
- 提示词里带项目目标/授权范围、最近对话历史、编排 API 清单，
  主 Agent 既能直接回答，也能据此派生/调整任务 —— 不是闲聊窗口。
- 只对运行中（Planning/Running/Reviewing）的项目开放：
  拉取型 Worker 的 claim 只扫这些状态的项目，否则消息会永久饿死。
"""
from __future__ import annotations

from . import db, registry
from .events import bus

ACTIVE_PROJECT_STATES = ("Planning", "Running", "Reviewing")
# 已收尾的项目也允许追问/追加任务（2026-11-20 用户需求：任务结束后继续跟主 Agent 对话）。
# 发消息时把项目拉回 Running —— claim 只扫活跃项目，不拉回来消息会永久饿死。
REVIVABLE_PROJECT_STATES = ("Completed", "Partially Completed", "Failed", "Cancelled", "Paused")
HISTORY_LIMIT = 10
WORKER_SESSION_LIMIT = 30

_ORCH_API = (
    "如需调整编排，可调用平台本机 API（仅本机回环、无需鉴权，用 curl 直接打）：\n"
    "- POST /api/tasks/{task_id}/children  派生子任务\n"
    "    body: {goal, capability?, title?, executor?}\n"
    "    executor 填执行终端名字或 id（如 \"Codex CLI\" / \"Claude Code\" / \"pi Agent\"），\n"
    "    是软偏好：指名的终端优先领活，它离线或满载时其它终端兜底，不会把任务丢掉。\n"
    "- GET  /api/tasks/{task_id}/children  查看已派生分支\n"
    "- POST /api/tasks/{task_id}/message   body {text}  给任务留言\n"
    "- POST /api/tasks/{task_id}/gate      body {gate: continue|stop}  继续/急停\n"
    "例：\n"
    "  curl -s -X POST http://127.0.0.1:8000/api/tasks/{task_id}/children \\\n"
    "    -H 'Content-Type: application/json' \\\n"
    "    -d '{\"goal\":\"要它做的事\",\"title\":\"短标题\",\"executor\":\"Codex CLI\"}'\n"
)


def _meta(task: dict) -> dict:
    return db.jloads(task.get("meta"), {}) or {}


def _payload(task: dict) -> dict:
    return db.jloads(task.get("payload"), {}) or {}


def _is_steer(task: dict) -> bool:
    return bool(_meta(task).get("steer"))


def _project(project_id: str) -> dict:
    row = db.q1("SELECT * FROM projects WHERE id=?", (project_id,))
    if not row:
        raise ValueError("项目不存在")
    return row


def _history_text(project_id: str) -> str:
    """最近几轮引导与回复，拼进下一条提示词，弥补每条消息都是新 CLI 会话。"""
    rows = db.q(
        "SELECT * FROM tasks WHERE project_id=? ORDER BY created_at DESC LIMIT 200",
        (project_id,),
    )
    steer = [r for r in rows if _is_steer(r)][:HISTORY_LIMIT]
    steer.reverse()
    lines = []
    for r in steer:
        user_text = str(r.get("description") or "").strip()
        if user_text:
            lines.append(f"操作员：{user_text}")
        reply = str(r.get("output") or "").strip()
        if reply:
            lines.append(f"主 Agent：{reply[:800]}")
        elif str(r.get("error") or "").strip():
            lines.append(f"主 Agent：（执行失败）{str(r.get('error'))[:200]}")
    return "\n".join(lines[-40:])


def post(project_id: str, text: str, mode: str = "ask") -> dict:
    """发一条引导消息，返回排队的任务 id。

    mode:
      - "ask"（默认，纯问答）：只问答、不改项目状态、不触发收尾或新报告。
        任务带 chat_only 标记，claim 允许领取非活跃项目里的这类任务。
      - "task"（派新任务）：把已收尾项目拉回 Running，按正常调度执行，
        跑完重新收尾并生成新版本报告。
    """
    text = str(text or "").strip()
    if not text:
        raise ValueError("text 必填")
    if len(text) > 4000:
        text = text[:4000]
    mode = str(mode or "ask").strip().lower()
    if mode not in ("ask", "task"):
        raise ValueError(f"未知的对话模式：{mode}（只支持 ask / task）")

    project = _project(project_id)
    status = str(project.get("status") or "")
    revived = False
    if mode == "task" and status not in ACTIVE_PROJECT_STATES:
        if status not in REVIVABLE_PROJECT_STATES:
            raise ValueError(
                f"项目状态为 {status or '未知'}，请先启动项目再派新任务"
            )
        # 派任务模式：把已收尾项目拉回 Running，否则 claim 领不到这条消息。
        # 与 engine 里「重新排队把项目拉回调度」同一个口径。
        db.x(
            "UPDATE projects SET status='Running', paused_reason='', updated_at=? WHERE id=?",
            (db.now(), project_id),
        )
        revived = True
        bus.publish(
            "project.reopened",
            f"项目「{project.get('name') or project_id}」因追加任务重新进入运行态",
            project_id=project_id, actor="operator",
            payload={"from": status, "to": "Running"},
        )
    # ask 模式：草稿项目连目标都没填，没法问答；其它状态（含终态）直接发，
    # 不碰项目状态 —— 这是「纯问答不触发收尾」的关键。
    elif mode == "ask" and status == "Draft":
        raise ValueError("草稿项目还不能问答，请先启动项目")
    master = registry.get_master()
    if not master:
        raise RuntimeError("尚未设置主 Agent，请先到「Agent 池」指定一个终端为主 Agent")

    kind = str(master.get("kind") or "").lower()
    chat_only = (mode == "ask")
    meta = {"preassigned": True, "steer": True, "chat_only": chat_only}
    # 拉取型主 Agent 的任务不能让 engine 推模式抢走（推模式不带对话上下文）。
    if kind == "remote":
        meta["steer_skip_push"] = True

    mode_hint = (
        "这次是【纯问答】：只需依据会话历史和已归档报告回答问题，不要派发新任务、"
        "不要发起攻击或扫描，也不要改写报告。" if chat_only else
        "这次是【追加任务】：可以规划并执行新的验证步骤，产出会进入新版本报告。"
    )
    # task_id 必须在拼 payload 之前生成：编排 API 的 URL 里要带真实 id。
    # 以前是先拼 payload、再 new_id，于是主 Agent 收到的是字面量 {task_id} ——
    # 它不知道自己的任务 id，/children 根本调不出去，这就是历史上父子任务一直是 0 条
    # 的直接原因（不是它不想派活，是地址栏里留着个没填的空）。
    task_id = db.new_id("tk")

    payload = {
        "assigned_agent": master["id"],
        "steer": True,
        "chat": True,
        "chat_only": chat_only,
        "mode_hint": mode_hint,
        "needs": "read",
        "chat_history": _history_text(project_id),
        "orch_api": _ORCH_API.replace("{task_id}", task_id).replace("{project_id}", project_id),
        "project_goal": str(project.get("goal") or ""),
        "project_targets": str(project.get("targets") or "[]"),
        "self_task_id": task_id,
    }
    db.x(
        "INSERT INTO tasks(id, project_id, title, description, capability, status, "
        "agent_id, priority, risk, payload, meta, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            task_id, project_id, "主 Agent 引导", text, "agent_task", "Ready",
            master["id"], 80, "passive",
            db.jdumps(payload), db.jdumps(meta), db.now(), db.now(),
        ),
    )
    bus.publish(
        "chat.steer", f"给主 Agent 发{'问答' if chat_only else '任务'}：{text[:60]}",
        project_id=project_id, task_id=task_id, actor="operator",
        payload={"task_id": task_id, "master": master.get("name") or "", "mode": mode},
    )
    return {
        "task_id": task_id,
        "status": "queued",
        "master": {"id": master["id"], "name": master.get("name") or "", "kind": kind},
        "mode": "pull" if kind == "remote" else "push",
        "chat_mode": mode,
        # 前端据此提示「项目已从收尾状态重新激活」（只有 task 模式会）
        "revived": revived,
        "revived_from": status if revived else "",
    }


def thread(project_id: str, limit: int = 50) -> dict:
    """会话内容 + 左侧会话树（主 Agent / 规划 Planner / Workers）。"""
    project = _project(project_id)
    master = registry.get_master()
    rows = db.q(
        "SELECT * FROM tasks WHERE project_id=? ORDER BY created_at DESC LIMIT 500",
        (project_id,),
    )
    steer_rows = [r for r in rows if _is_steer(r)][:max(1, min(limit, 200))]
    # 查询用 DESC 只是为了「取最近 N 条」；会话流必须按时间正序展示。
    # 不反转的话前端是「新的在上、旧的下」，还会自动滚到最旧的底部 ——
    # 用户看到的时间顺序是反的（2026-12-03 实测截图：17:14 在 16:06 上面）。
    steer_rows.reverse()
    messages = [{
        "id": r["id"],
        "text": str(r.get("description") or ""),
        "at": r.get("created_at") or "",
        "status": r.get("status") or "",
        "reply": str(r.get("output") or ""),
        "reply_at": r.get("updated_at") or "",
        "error": str(r.get("error") or ""),
    } for r in steer_rows]

    planning = [r for r in rows if str(r.get("capability") or "") == "planning"]
    workers = [r for r in rows if not _is_steer(r)
               and str(r.get("capability") or "") != "planning"][:WORKER_SESSION_LIMIT]
    sessions = [{
        "id": "master",
        "kind": "master",
        "title": f"主 Agent · 编排会话（{(master or {}).get('name') or '未设置'}）",
        "count": len(steer_rows),
        "status": (master or {}).get("status") or "offline",
    }, {
        "id": "planner",
        "kind": "planner",
        "title": "规划 Planner · 态势研判",
        "count": len(planning),
        "status": project.get("status") or "",
    }]
    sessions.extend({
        "id": r["id"],
        "kind": "worker",
        "title": str(r.get("title") or "任务"),
        "status": r.get("status") or "",
        "agent_id": r.get("agent_id") or "",
    } for r in workers)

    return {
        "project": {
            "id": project["id"], "name": project.get("name") or "",
            "goal": project.get("goal") or "", "status": project.get("status") or "",
        },
        "master": None if not master else {
            "id": master["id"], "name": master.get("name") or "",
            "kind": master.get("kind") or "", "status": master.get("status") or "",
        },
        "messages": messages,
        "sessions": sessions,
        # 已收尾的项目也能继续追问 —— 发消息时会把它拉回 Running（见 post）
        "can_send": bool(master) and str(project.get("status") or "") in (
            ACTIVE_PROJECT_STATES + REVIVABLE_PROJECT_STATES),
        "project_status": str(project.get("status") or ""),
        "will_revive": str(project.get("status") or "") in REVIVABLE_PROJECT_STATES,
        # 前端据此解释两种模式：ask 不碰项目状态，task 会重新激活
        "ask_only_no_revive": True,
    }
