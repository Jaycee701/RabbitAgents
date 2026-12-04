"""冲突检测：多路并行产出一致性核对。

为什么需要
----------
多 Agent 协同的核心风险不是「干不完」，而是**各干各的还都说自己对**：
第 1 路说「有 SQL 注入」，第 2 路说「没有 SQL 注入」。
汇总节点只是把两段话拼在一起，读者看到的是自相矛盾的报告 —— 那不是协同，是噪音。

所以这里在汇总前做一次机械的一致性核对，把「谁和谁冲突」标出来。

判定口径（刻意保守）
--------------------
只做**高置信度**的机械匹配，不做语义推理：
1. 同一「发现项」在两路里严重度评级相反 → 硬冲突（必须人工/仲裁处理）
2. 同一对象被两路给出相反的结论（发现 vs 未发现）→ 软冲突（值得提示）
3. 结论关键词层面的直接否定（「存在 X」vs「不存在 X」）→ 软冲突

为什么保守：宁可漏报也不误报。误报的冲突会让人去查根本没冲突的地方，
那比不报更糟。真正的语义级矛盾交给 LLM 审查（见 reviewer）。

用法
----
    from backend.master import conflict
    report = conflict.detect(project_id)
    # report = {"conflicts": [...], "lanes": N, "checked": M}
"""
from __future__ import annotations

import re

from .. import db, registry
from ..events import bus

# 结论层面的否定词对：出现「不存在 X」且别处出现「存在 X」→ 软冲突
# （2026-12-02 评审：原来「不存在」写了两条一模一样的正则，删掉重复项）
_NEGATION_PATTERNS = [
    (re.compile(r"不存在\s*([^，。；\n]{2,20})"), 1),
    (re.compile(r"未发现\s*([^，。；\n]{2,20})"), 1),
    (re.compile(r"没有\s*([^，。；\n]{2,20})"), 1),
]
_POSITIVE = re.compile(r"(存在|发现了|确认有|可以确认)\s*([^，。；\n]{2,20})")

# 高严重度词（用于「同项不同级」判定）
_SEVERE_HIGH = {"critical", "high", "严重", "高危", "致命"}
_SEVERE_LOW = {"info", "low", "informational", "低", "提示", "轻微", "none"}


def _lane_tasks(project_id: str) -> list[dict]:
    """本项目里带 lane 标记的并行任务（按 lane 排序）。"""
    rows = db.q(
        "SELECT * FROM tasks WHERE project_id=? AND status='Completed' ORDER BY created_at",
        (project_id,),
    )
    out = []
    for row in rows:
        task = db.parse_task(row)
        payload = task.get("payload") or {}
        if not payload.get("lane"):
            continue
        # 汇总节点（report_writing 等）本身就是在复述其它路，把它算进冲突检测
        # 会让「汇总引用了一路的结论」被误判成「两路互相矛盾」。
        if str(task.get("capability") or "") in registry.META_CAPABILITIES:
            continue
        task["lane"] = payload.get("lane")
        task["lane_label"] = payload.get("lane_label") or ""
        out.append(task)
    return out


def _findings(task: dict) -> list[dict]:
    """把任务产出里的 findings 归一化成 list[dict]。

    外部 Agent 完全可能把 findings 给成 {"sql_injection": {...}} 甚至一段字符串；
    这里直接 .get 会在汇总阶段抛 AttributeError，导致整个项目收尾时报告生不出来。
    """
    data = task.get("output_data") or {}
    if not isinstance(data, dict):
        return []
    raw = data.get("findings")
    if isinstance(raw, dict):
        out: list[dict] = []
        for key, value in raw.items():
            if isinstance(value, dict):
                item = dict(value)
                item.setdefault("title", str(key))
            else:
                item = {"title": str(key), "detail": str(value)}
            out.append(item)
        return out
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def _severity(value: str) -> str:
    # 归一化：大小写 + 常见尾随标点（「high.」「高危，」这类写法不该让
    # 同级判定失效）。保留中英文原词，_SEVERE_* 词表两边都收了。
    s = str(value or "").strip().lower()
    return s.strip(" .，,、;；!！")


def _is_high(sev: str) -> bool:
    # 只把 high/critical 视为「高危」。medium 不是 high —— 否则
    # medium vs low 也会被标成高危冲突，误报比漏报更让人不信这个检测。
    return sev in _SEVERE_HIGH


def _is_low(sev: str) -> bool:
    return sev in _SEVERE_LOW


def _claims(text: str) -> list[str]:
    """抽出正文里的「存在 X」类断言。"""
    return [m.group(2).strip() for m in _POSITIVE.finditer(text or "")]


def _negations(text: str) -> list[str]:
    """抽出正文里的「不存在 X」类断言。"""
    out: list[str] = []
    for pattern, _ in _NEGATION_PATTERNS:
        for m in pattern.finditer(text or ""):
            out.append(m.group(1).strip())
    return out


def detect(project_id: str) -> dict:
    """检测多路产出之间的冲突。返回结构化报告（不抛异常）。"""
    lanes = _lane_tasks(project_id)
    result = {"conflicts": [], "lanes": len(lanes), "checked": 0}
    if len(lanes) < 2:
        return result

    # ---- 1) 同一发现项，严重度评级相反 → 硬冲突 ----
    # 用标题做键：同一件事被两路评估成不同严重度，是必须人工裁决的分歧。
    by_title: dict[str, list[tuple[dict, dict]]] = {}
    for task in lanes:
        for item in _findings(task):
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            by_title.setdefault(title, []).append((task, item))

    for title, entries in by_title.items():
        if len(entries) < 2:
            continue
        sevs = {_severity(item.get("severity")): (task, item) for task, item in entries}
        if len(sevs) < 2:
            continue
        if any(_is_high(s) for s in sevs) and any(_is_low(s) for s in sevs):
            a = next(iter(entries))[0]
            b = entries[-1][0]
            result["conflicts"].append({
                "kind": "severity_mismatch",
                "severity": "high",
                "subject": title,
                "detail": f"「{title}」在不同路被评成不同严重度："
                          + "、".join(f"{_severity(i.get('severity')) or '未标'}" for _, i in entries),
                "lanes": [a.get("lane"), b.get("lane")],
            })

    # ---- 2) 结论直接互斥（存在 X vs 不存在 X）→ 软冲突 ----
    # 以 task id 为键、lane 只用于展示：LLM 可能给出重复 lane，
    # 用 lane 做主键会让两路正文互相覆盖，冲突检测静默失效。
    texts = {t["id"]: (t, t.get("output") or "") for t in lanes}
    positives: list[tuple[str, int, str]] = []
    negatives: list[tuple[str, int, str]] = []
    for tid, (task, text) in texts.items():
        lane = task.get("lane")
        for claim in _claims(text):
            positives.append((tid, lane, claim))
        for neg in _negations(text):
            negatives.append((tid, lane, neg))

    seen_pairs: set[tuple[str, str]] = set()
    for tid_a, lane_a, pos in positives:
        for tid_b, lane_b, neg in negatives:
            if tid_a == tid_b:
                continue
            # 「不存在 X」与「存在 X」：X 有交集才可能真是互斥
            if not (pos and neg):
                continue
            if pos not in neg and neg not in pos:
                # 允许部分包含（"XSS" vs "存储型XSS"）。前缀放宽到 2 字太松
                # （"SQL注入" vs "命令注入" 会误报），改为要求共享前缀 ≥3 字。
                shared = 0
                for a, b in zip(pos, neg):
                    if a != b:
                        break
                    shared += 1
                if shared < 3:
                    continue
            key = (pos, neg)
            if key in seen_pairs:
                continue
            seen_pairs.add(key)
            result["conflicts"].append({
                "kind": "contradiction",
                "severity": "medium",
                "subject": pos,
                "detail": f"第 {lane_a} 路称「{pos}」，第 {lane_b} 路称「{neg}」",
                "lanes": [lane_a, lane_b],
            })

    result["checked"] = len(lanes)
    if result["conflicts"]:
        high = sum(1 for c in result["conflicts"] if c["severity"] == "high")
        bus.publish(
            "collab.conflict",
            f"检测到 {len(result['conflicts'])} 处分路冲突（{high} 处高危）",
            project_id=project_id,
            actor="Rabbit Master",
            level="error" if high else "warn",
            payload={"conflicts": result["conflicts"][:6], "lanes": len(lanes)},
        )
        db.audit("Rabbit Master", "collab.conflict", project_id,
                 {"count": len(result["conflicts"]), "high": high})
    return result


def summary_text(report: dict) -> str:
    """把冲突报告渲染成一段可塞进汇总正文的文字。"""
    conflicts = report.get("conflicts") or []
    if not conflicts:
        return ""
    lines = ["", "### 分路冲突提示", ""]
    for item in conflicts:
        mark = "【高危】" if item.get("severity") == "high" else "【待核】"
        lines.append(f"- {mark} {item.get('detail')}")
    lines.append("")
    lines.append("以上为各路产出之间的机械差异，供人工复核；最终判断以复核结论为准。")
    return "\n".join(lines)
