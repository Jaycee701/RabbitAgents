"""项目汇总导出（优化建议 #8）。

把 findings / verdict_log / attack_graph 三份数据合成一份完整 Markdown，
一页拿走「发现了什么、复核怎么说、攻击面长什么样」。

**为什么只做 Markdown 不做 PDF**（别指望零依赖变出 PDF）：
项目硬约束是「零第三方依赖（Python 标准库）」。reportlab/weasyprint 都是
第三方；手写 PDF 生成器要处理字体/中文编码/分页，几百行代码换一个
「下载 .pdf」的按钮，性价比太低且中文极易乱码。Markdown 可直接进
Typora/VSCode 导出 PDF，交付链不断。真要原生 PDF 再说，不在这里假装有。
"""
from __future__ import annotations

import re
from typing import Any

from . import attackgraph, db
from .master import reporter

_SEV_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4, "unknown": 9}
_SEV_LABEL = {
    "critical": "严重", "high": "高危", "medium": "中危",
    "low": "低危", "info": "信息", "unknown": "未知",
}


def _sev(item: dict) -> str:
    return str(item.get("severity") or "unknown").lower()


def _cell(value: Any) -> str:
    """Markdown 表格单元格：转义竖线与换行，避免把表格撑散。"""
    return str(value if value is not None else "").replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def build_markdown(project_id: str) -> tuple[str, dict]:
    """返回 (markdown 文本, 统计摘要)。项目不存在返回空文本。"""
    project = db.q1("SELECT * FROM projects WHERE id=?", (project_id,))
    if not project:
        return "", {}

    findings = reporter.collect_findings(project_id)
    findings.sort(key=lambda f: (_SEV_ORDER.get(_sev(f), 9), str(f.get("title") or "")))
    verdicts = db.q(
        "SELECT v.*, t.title AS task_title FROM verdict_log v "
        "LEFT JOIN tasks t ON t.id=v.task_id "
        "WHERE v.project_id=? ORDER BY v.created_at DESC LIMIT 200",
        (project_id,),
    )
    graph = attackgraph.build(project_id)

    sev_count: dict[str, int] = {}
    for f in findings:
        s = _sev(f)
        sev_count[s] = sev_count.get(s, 0) + 1

    lines: list[str] = []
    lines.append(f"# {project.get('name') or project_id} · 汇总导出")
    lines.append("")
    lines.append(f"- 生成时间：{db.now()}")
    # targets 在库里是 JSON 数组字符串，解成「a, b」再显示，别让报告里出现 ["a","b"]。
    try:
        targets_raw = db.jloads(project.get("targets"), [])
        targets_text = ", ".join(str(t) for t in targets_raw) if isinstance(targets_raw, list) else str(targets_raw)
    except (TypeError, ValueError):
        targets_text = str(project.get("targets") or "")
    lines.append(f"- 目标：{_cell(targets_text)}")
    lines.append(f"- 交战规则（ROE）：{len(str(project.get('roe') or ''))} 字符（全文见项目详情）")
    lines.append(f"- 发现项：{len(findings)} 条 · 复核裁决：{len(verdicts)} 条 · 攻击图节点：{len(graph.get('nodes') or [])} 个")
    lines.append("")

    # §1 发现总表
    lines.append("## 1. 关键发现")
    lines.append("")
    if not findings:
        lines.append("_本轮未发现确定性问题。_")
    else:
        lines.append("| 严重度 | 标题 | 目标/端点 | 状态 | 来源任务 |")
        lines.append("|---|---|---|---|---|")
        for f in findings:
            s = _sev(f)
            lines.append("| {sev} | {title} | {target} | {status} | {task} |".format(
                sev=_SEV_LABEL.get(s, s),
                title=_cell(f.get("title")),
                target=_cell(f.get("endpoint") or f.get("target")),
                status=_cell(f.get("status")),
                task=_cell(f.get("task")),
            ))
        lines.append("")
        # 详情逐条展开（带证据原文）
        for i, f in enumerate(findings, 1):
            lines.append(f"### 1.{i} {_cell(f.get('title') or '(无标题)')}")
            lines.append("")
            lines.append(f"- 严重度：{_SEV_LABEL.get(_sev(f), _sev(f))} · 置信度：{_cell(f.get('confidence'))} · 状态：{_cell(f.get('status'))}")
            if f.get("target"):
                lines.append(f"- 目标：{_cell(f.get('target'))}")
            if f.get("endpoint"):
                lines.append(f"- 端点：{_cell(f.get('endpoint'))}")
            if f.get("detail"):
                lines.append("")
                lines.append(str(f["detail"]).strip())
            ev = f.get("evidence_detail") or f.get("evidence")
            ev_items: list[dict] = []
            if isinstance(ev, dict):
                if ev.get("request") or ev.get("response"):
                    ev_items.append(ev)
                raw_ev = ev.get("raw")
                if isinstance(raw_ev, list):
                    ev_items.extend(x for x in raw_ev if isinstance(x, dict))
                elif isinstance(raw_ev, dict):
                    ev_items.append(raw_ev)
            elif isinstance(ev, list):
                ev_items.extend(x for x in ev if isinstance(x, dict))
            for idx_ev, ev_item in enumerate(ev_items[:3]):
                req, resp = ev_item.get("request"), ev_item.get("response")
                if req or resp:
                    blocks = []
                    if req:
                        blocks.append(f"--- request ---\n{_clip(req)}")
                    if resp:
                        blocks.append(f"--- response ---\n{_clip(resp)}")
                    body_txt = "\n".join(blocks)
                    fence = "`" * max(3, max((len(m.group(0)) for m in re.finditer(r"`+", body_txt)), default=0) + 1)
                    lines.append("")
                    lines.append("**证据**（原始报文）" if idx_ev == 0 else f"**证据 #{idx_ev + 1}**")
                    lines.append("")
                    lines.append(f"{fence}text")
                    lines.append(body_txt)
                    lines.append(fence)
            lines.append("")

    # §2 复核裁决
    lines.append("## 2. 复核裁决记录")
    lines.append("")
    if not verdicts:
        lines.append("_无复核记录。_")
    else:
        lines.append("| 时间 | 动作 | 裁决 | Agent | 任务 | 意见 |")
        lines.append("|---|---|---|---|---|---|")
        for v in verdicts:
            lines.append("| {ts} | {action} | {decision} | {agent} | {task} | {comment} |".format(
                ts=_cell(v.get("created_at")),
                action=_cell(v.get("action")),
                decision=_cell(v.get("decision")),
                agent=_cell(v.get("agent_name") or v.get("agent_id")),
                task=_cell(v.get("task_title")),
                comment=_cell(v.get("comment")),
            ))
        lines.append("")

    # §3 攻击图
    lines.append("## 3. 攻击面概览")
    lines.append("")
    stats = graph.get("stats") or {}
    lines.append(f"- 资产节点：{stats.get('assets', len(graph.get('nodes') or []))}")
    lines.append(f"- 发现节点：{stats.get('findings', 0)}")
    lines.append(f"- 节点总数：{len(graph.get('nodes') or [])} · 边：{len(graph.get('edges') or [])}")
    if graph.get("empty"):
        lines.append(f"- {_cell(graph['empty'])}")
    lines.append("")
    lines.append("| 层级 | 节点 | 状态 |")
    lines.append("|---|---|---|")
    for n in (graph.get("nodes") or [])[:150]:
        lines.append("| {layer} | {label} | {state} |".format(
            layer=_cell(n.get("layer")),
            label=_cell(n.get("label") or n.get("name") or n.get("id")),
            state=_cell(n.get("state") or n.get("severity")),
        ))
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append("_本导出由 RabbitAgents 汇总生成，证据原文未经修饰；裁决意见来自复核模型，仅供参考。_")

    summary = {
        "project": project.get("name") or project_id,
        "findings": len(findings),
        "severity": sev_count,
        "verdicts": len(verdicts),
        "nodes": len(graph.get("nodes") or []),
    }
    return "\n".join(lines), summary


def _clip(value: Any, limit: int = 4000) -> str:
    s = str(value)
    return s if len(s) <= limit else s[:limit] + "\n…（截断，完整报文见项目详情）"
