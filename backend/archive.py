"""删除会话前的运行归档：把分析产物固化成一份可读 Markdown。

为什么需要（2026-11-13）
--------------------------
删会话会级联清掉 `tasks` / `reports` / `plan_versions`，但**事件流保留** ——
主 Agent 当时的整体分析、攻击面覆盖表、每条分工理由其实都还在库里，
只是界面上再也没有入口。用户删完之后只看到「没有任何记录」，以为全丢了。

与其让人以后翻 SQL，不如删之前落一份快照到 `data/archive/`：
- 删完仍能翻：文件在磁盘上，不依赖数据库
- 不改 schema、不动界面：删除路径上多一次写文件，风险最低
- 归档失败绝不阻断删除（`_purge_project` 里 catch 住）
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from . import db

ARCHIVE_DIR = Path(__file__).resolve().parent.parent / "data" / "archive"

_TIMELINE_TYPES = {
    "project.created", "project.started", "plan.queued", "plan.ready",
    "project.finished", "project.cancelled", "report.generated",
    "task.completed", "task.failed", "agent.none",
}


def _md_cell(text: str, limit: int = 160) -> str:
    s = str(text or "").replace("|", "\\|").replace("\n", " ").strip()
    return s[:limit]


def dump(pid: str) -> Path | None:
    """导出该项目的分析快照；项目不存在或没有事件时返回 None。"""
    proj = db.q1("SELECT * FROM projects WHERE id=?", (pid,))
    if not proj:
        # 会话已经删掉了 —— 但这正是「删了也想能翻」的场景：项目行没了、
        # 事件还在，就从事发时的 project.created 消息把名字捞回来继续归档。
        born = db.q1(
            "SELECT message, ts FROM events WHERE project_id=? AND type='project.created' "
            "ORDER BY id LIMIT 1", (pid,))
        if not born:
            return None
        name = str(born.get("message") or "").replace("新建项目：", "").strip() or pid
        proj = {"name": name, "status": "已删除", "goal": "", "targets": "",
                "created_at": born.get("ts"), "updated_at": ""}
    events = db.q("SELECT ts,type,message,payload FROM events WHERE project_id=? ORDER BY id", (pid,))
    if not events:
        return None

    analysis: dict = {}
    assignments: list[str] = []
    timeline: list[str] = []
    plan_steps = 0
    for e in events:
        etype = str(e.get("type") or "")
        if etype == "plan.analysis":
            try:
                analysis = json.loads(e.get("payload") or "{}") or {}
            except ValueError:
                analysis = {}
        elif etype == "plan.assignment":
            assignments.append(str(e.get("message") or ""))
        elif etype == "plan.ready":
            try:
                plan_steps = int(json.loads(e.get("payload") or "{}").get("steps") or 0)
            except (ValueError, TypeError):
                plan_steps = 0
        if etype in _TIMELINE_TYPES:
            timeline.append(f"- `{str(e.get('ts'))[11:19]}` {etype} · {_md_cell(e.get('message'), 120)}")

    coverage = analysis.get("coverage") or []
    total = len(coverage)
    tested = sum(1 for c in coverage if c.get("decision") == "测")
    # 会话删了以后 tasks 表是空的，但 plan.ready 里记着当时拆了几步 —— 以事件为准
    task_count = db.q1("SELECT COUNT(*) AS n FROM tasks WHERE project_id=?", (pid,))["n"] or plan_steps

    lines = [
        f"# {proj.get('name') or pid} · 运行归档",
        "",
        f"- 项目 ID：`{pid}`",
        f"- 状态：{proj.get('status')}",
        f"- 目标：{_md_cell(proj.get('goal'), 400)}",
        f"- 授权范围：{_md_cell(proj.get('targets'), 400)}",
        f"- 创建：{proj.get('created_at')}　最后更新：{proj.get('updated_at')}",
        f"- 归档时间：{datetime.now().isoformat(timespec='seconds')}",
        f"- 任务数：{task_count}　攻击面覆盖：{total} 条（测 {tested} / 不测 {max(0, total - tested)}）",
        "",
    ]

    if analysis.get("analysis"):
        lines += ["## 任务整体分析", "", str(analysis["analysis"]).strip(), ""]

    if coverage:
        lines += ["## 攻击面覆盖", "", "| # | 攻击面 | 决定 | 对应步骤 / 不测原因 |", "|---|---|---|---|"]
        for i, c in enumerate(coverage, 1):
            mark = "测" if c.get("decision") == "测" else "不测"
            tail = c.get("step_key") or c.get("reason") or ""
            lines.append(f"| {i} | {_md_cell(c.get('surface'))} | {mark} | {_md_cell(tail, 260)} |")
        lines.append("")

    assess = analysis.get("agent_assessment") or []
    if assess:
        lines += ["## 各 Agent 能力研判", ""]
        for row in assess:
            lines.append(f"- **{_md_cell(row.get('name'), 40)}**：{_md_cell(row.get('assessment'), 600)}")
            for s in (row.get("sources") or [])[:3]:
                lines.append(f"  - 来源：{_md_cell(s, 200)}")
        lines.append("")

    if assignments:
        lines += ["## 分工与理由", ""]
        for a in assignments:
            lines.append(f"- {_md_cell(a, 700)}")
        lines.append("")

    if timeline:
        lines += ["## 时间线", ""] + timeline[-40:] + [""]

    try:
        ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
        # 按项目 ID 命名、覆盖写：同一项目反复归档只留最新一份，不堆垃圾
        path = ARCHIVE_DIR / f"{pid}.md"
        path.write_text("\n".join(lines), encoding="utf-8")
        return path
    except OSError:
        return None
