"""Rabbit Master Planner：计划字段清洗与输入目标校验。

2026-11-05 起平台不再自带规划器：**规划由主 Agent（用它自己的模型）完成**。
2026-11-12 起平台不再给任务 / Agent 打任何分类标签：本模块原有的
`KINDS` / `CAPABILITY_POOL` / `KIND_BY_CAPABILITY` / `_KIND_KEYWORDS` /
`infer_kind` 整组「任务类型标签」词表已移除，capability 也不再做白名单改写。

现在只保留两件与「主 Agent 计划」配套的事：
1. `classify` —— **输入目标的意图校验**（安全评估类目标必须声明授权范围）。
   它只用于建项目前置校验，不参与任务分发，也不是给任务或 Agent 打分类；
2. `_validate` —— 主 Agent 回报的计划字段清洗（agent_plan.parse 复用），
   并原样透传主 Agent 产出的「任务整体分析」与「各 Agent 能力研判」。

任务归谁**只**取决于主 Agent 的整体分析与能力研判结果（`assign_to` →
`payload.assigned_agent`），平台不解析、不分类、不按标签评分。
原「平台直调 LLM（master.llm）」与「启发式模板」两条代拆路径已移除。
"""
from __future__ import annotations

import json
import re

from .. import db


# ---- Agent 自由模式 ----

def freedom_enabled() -> bool:
    """平台是否处于「不规定测什么 / 怎么测」的自由模式（默认开）。

    自由模式下：计划字段不截断、步数只留防御性上限。
    ROE / 范围校验 / 审批 / 审计不受影响 —— 那是授权边界，不是方法限制。
    """
    try:
        val = str(db.get_setting("agent.freedom", "true")).strip().lower()
    except Exception:  # noqa: BLE001 - 设置读不到时按自由模式走
        return True
    return val not in ("0", "false", "no", "off")


# ---- 输入目标校验（不是任务/Agent 分类，不参与分发） ----

KEYWORDS_SECURITY = ("安全", "渗透", "漏洞", "扫描", "渗透测试", "pentest", "scan", "vuln", "资产", "攻击面")
# 代码审计类关键词。「注入 / sql / xss / 越权」必须算进来：否则
# 「排查代码里的 SQL 注入漏洞」会和 security 打平，再按字典顺序落到 security，
# 跑出一套需要授权目标的渗透任务。
KEYWORDS_CODE = ("代码", "审查", "审计", "复用", "规范", "缺陷", "静态", "code review", "重构")
KEYWORDS_DATA = ("数据", "统计", "报表", "趋势", "画像", "指标", "分析表")
KEYWORDS_BRIDGE = ("dsh", "deepseek harness", "workbuddy", "claude", "外部 agent", "外部agent",
                   "交给 agent", "交给agent", "让 agent", "让agent",
                   "桥接 agent", "cli agent")

# 平票时的优先顺序：越靠前越优先。security 最靠后 —— 它是唯一会触发
# 「必须有授权目标」硬校验的意图，误判的代价最大（直接 400，项目建不出来）。
INTENT_TIE_ORDER = ("bridge", "code", "data", "security")


def _classify(goal: str) -> str:
    """按命中的关键词条数计分，而不是「先匹配到谁就算谁」。

    这只判断**用户输入的目标**属于哪一类，用于建项目前的前置校验；
    结果不写进任务、不参与派发、不影响任何 Agent 的选择。
    """
    text = (goal or "").lower()
    scores = {
        "bridge": 2 * sum(1 for k in KEYWORDS_BRIDGE if k in text),
        "security": sum(1 for k in KEYWORDS_SECURITY if k in text),
        "code": sum(1 for k in KEYWORDS_CODE if k in text),
        "data": sum(1 for k in KEYWORDS_DATA if k in text),
    }
    best = max(
        scores,
        key=lambda k: (scores[k], -INTENT_TIE_ORDER.index(k)),
    )
    return best if scores[best] > 0 else "generic"


def classify(goal: str) -> str:
    """对外暴露的输入目标校验，供 API 在创建项目前判断是否需要授权范围。"""
    return _classify(goal)


# ---- 计划字段清洗（主 Agent 回报的计划都过这里） ----

def _validate(raw: dict) -> dict | None:
    """清洗主 Agent 的计划；不替它决定能力、类型或分工。

    `analysis` / `agent_assessment` 是主 Agent 的显式分析产物，平台只做
    长度与结构上的保护，不改内容、不从中推导任何分类。
    """
    if not isinstance(raw, dict):
        return None
    freedom = freedom_enabled()
    steps = raw.get("steps")
    if not isinstance(steps, list) or not steps:
        return None
    # 旧模式：超出 64 步直接判计划无效（保留原行为）。
    # 自由模式：不因步数废掉整份计划，只留一个防 OOM 的防御性截断。
    if not freedom and len(steps) > 64:
        return None
    steps = steps[:512] if freedom else steps

    def clip(value, limit: int) -> str:
        """自由模式不替主 Agent 省 token：它愿意写多细就原样送多细。"""
        s = str(value or "")
        return s if freedom else s[:limit]

    seen: set[str] = set()
    clean: list[dict] = []
    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            return None
        key = str(step.get("key") or f"step{idx + 1}").strip()
        key = re.sub(r"[^A-Za-z0-9_\-]", "", key) or f"step{idx + 1}"
        if key in seen:
            key = f"{key}_{idx}"
        title = str(step.get("title") or "").strip()
        if not title:
            return None
        deps = [str(d) for d in (step.get("depends_on") or []) if str(d) in seen]
        risk = str(step.get("risk") or "passive").lower()
        if not freedom and risk not in ("passive", "active", "destructive"):
            risk = "passive"
        constraints = step.get("constraints")
        if isinstance(constraints, str):
            constraints = [constraints]
        if not isinstance(constraints, list):
            constraints = []
        # capability 只是主 Agent 自己写的语义描述（DB 兼容列、报告与风险层仍读它），
        # 平台不校验白名单、不推断、不改写，也不用它匹配 Agent。
        capability = str(step.get("capability") or "analysis").strip()
        payload = step.get("payload") if isinstance(step.get("payload"), dict) else {}
        # 旧库/旧计划可能残留 kind，顺手清掉，不留分类痕迹。
        payload.pop("kind", None)
        clean.append(
            {
                "key": key,
                "title": clip(title, 200),
                "description": clip(step.get("description"), 8000),
                "objective": clip(step.get("objective"), 2000),
                "constraints": ([str(c) for c in constraints] if freedom
                                else [str(c)[:800] for c in constraints][:16]),
                "deliverable": clip(step.get("deliverable"), 1000),
                "acceptance": clip(step.get("acceptance"), 1500),
                "capability": capability,
                "risk": risk,
                "depends_on": deps,
                "payload": payload,
                # 每一步的匹配理由由主 Agent 自己写，平台只透传。
                "match_reason": clip(step.get("match_reason") or step.get("why"), 1000),
            }
        )
        seen.add(key)

    assessment: list[dict] = []
    raw_assessment = raw.get("agent_assessment") or []
    if isinstance(raw_assessment, list):
        for row in raw_assessment[:32]:
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or "").strip()[:60]
            note = str(row.get("assessment") or "").strip()[:1000]
            # sources 是主 Agent 引用「外部能力情报」的来源，界面与事件流都要能追溯
            raw_sources = row.get("sources") or []
            sources = ([str(s).strip()[:300] for s in raw_sources[:6]
                        if str(s).strip()] if isinstance(raw_sources, list) else [])
            if name or note:
                assessment.append({"name": name, "assessment": note, "sources": sources})

    # 攻击面覆盖表：主 Agent 自己列出的「该测哪些面」，逐条要么落到 step，
    # 要么写明为什么不做。平台只做结构与长度保护，不改判断。
    coverage: list[dict] = []
    raw_coverage = raw.get("coverage") or []
    if isinstance(raw_coverage, list):
        for row in raw_coverage[:64]:
            if not isinstance(row, dict):
                continue
            surface = str(row.get("surface") or "").strip()[:200]
            if not surface:
                continue
            decision = str(row.get("decision") or "").strip().lower()
            tested = decision in ("测", "测了", "要做", "test", "tested", "yes", "true", "1")
            # source 区分「目标点名要求」与「主 Agent 自主补测」：
            # 前者是验收核心，后者是增值项，界面要能分开看。
            src = str(row.get("source") or "").strip().lower()
            source = "goal" if src in ("goal", "目标", "要求", "required") else "self"
            coverage.append({
                "surface": surface,
                "decision": "测" if tested else "不测",
                "source": source,
                "step_key": str(row.get("step_key") or "").strip()[:60],
                "reason": str(row.get("reason") or "").strip()[:400],
            })

    return {
        "summary": str(raw.get("summary") or "")[:300],
        "steps": clean,
        "mode": "agent",
        # 目标解析单独成字段：让「它怎么理解委托」和「技术分析」分开可读，
        # 出了问题能一眼看出是理解偏了还是执行偏了。
        "goal_analysis": str(raw.get("goal_analysis") or "").strip()[:4000],
        "analysis": str(raw.get("analysis") or "").strip()[:8000],
        "agent_assessment": assessment,
        "coverage": coverage,
    }


def dump(plan_obj: dict) -> str:
    return json.dumps(plan_obj, ensure_ascii=False, indent=2)
