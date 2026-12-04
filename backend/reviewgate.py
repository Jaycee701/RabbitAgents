"""审批门复核层：规则闸之外的模型兜底 + 指纹留痕。
ARTEX 的工具审批门在规则之外还有一层**模型审查**：规则没覆盖到的命令，
交给模型裁决（allow / ask / deny），裁决时模型看到的是版本化的结构化上下文：

- 任务描述 / 目标 / 操作约束
- 工作目录、Worker 意图、当前轮输入
- **按 tool_use_id 配对**的近期工具执行记录（只保留配对成功的执行事实，
  排除 Agent 自述、未完成请求、平台拒绝反馈）
- 完整的 tool_name 与 arguments

裁决必须是 JSON decision + comment，且三种结果都要求说明
「实际操作 / 成功后的后果 / 命中规则」。

ARTEX 踩过的坑（我们必须避开）
-----------------
他们最初给裁判的 comment 上限是 500 汉字、MaxTokens=1024，**输出被截断 →
JSON 解析失败 → 按失败策略放行**。于是「模型没给出有效裁决」变成了
「默认允许」—— 一个典型的 fail-open 漏洞。

他们的修法是收紧协议（comment 降到 120 汉字、要求纯 JSON 不带前言），
从源头消除截断。**本模块采用更稳的做法**：
解析失败 / 拿不到裁决 一律 **fail-closed**（拒绝），绝不放行。

平台没有内置 LLM 客户端（LLM 都在用户自己的 Agent 那边），
所以复核由**外部专职 Agent** 执行 —— 复用已有的 http/remote Agent 通道，
不违背「平台不带大脑」的约定。

留痕
----
每次裁决都记录：实际送给模型的输入、SHA-256 指纹、裁决结果、裁决原文。
「自动放行」也要留痕 —— 否则事后无法解释「为什么这次没拦」。
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from . import db

# 裁决结果
ALLOW = "allow"
ASK = "ask"
DENY = "deny"
DECISIONS = (ALLOW, ASK, DENY)

# 送进模型的正文长度上限（字符）。
# 控制在这里而不是靠模型自觉 —— 上下文越长，输出越容易被截断，
# 而截断会让我们 fail-closed 误伤正常操作。
_MAX_INPUT = 12000

# 裁决 comment 的字数上限（汉字）。
# 比 ARTEX 的 120 更宽松一点，但仍在「几句话说清」的量级内 ——
# 目的是降低被截断的概率，而不是鼓励长篇大论。
_MAX_COMMENT = 200


def _fingerprint(text: str) -> str:
    """SHA-256 指纹。用于事后核对「当时到底给模型看了什么」。"""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def build_input(
    task: dict,
    action: str,
    reason: str,
    violations: list[dict] | None = None,
    project: dict | None = None,
) -> str:
    """组装送给复核模型的版本化输入。

    只放**配对成功的执行事实**：工具名 + 参数 + 结果摘要。
    排除 Agent 自述、未完成请求与平台拒绝反馈 —— 那些是「意图」不是「事实」，
    混进去会让模型基于想象裁决。
    """
    lines: list[str] = []
    lines.append("【任务】")
    lines.append(f"标题：{task.get('title') or ''}")
    lines.append(f"目标：{task.get('objective') or task.get('description') or ''}")
    lines.append(f"约束：{'；'.join(task.get('constraints') or []) or '（无）'}")
    lines.append(f"交付物：{task.get('deliverable') or ''}")

    if project:
        roe = str(project.get("roe") or "").strip()
        if roe:
            lines.append(f"交战规则(ROE)：{roe}")

    lines.append("")
    lines.append("【待裁决动作】")
    lines.append(f"动作：{action}")
    if reason:
        lines.append(f"规则侧理由：{reason}")
    if violations:
        hit = "；".join(
            f"{v.get('rule', '')}: {v.get('detail', '')}" for v in violations if isinstance(v, dict)
        )
        if hit:
            lines.append(f"命中规则：{hit}")

    lines.append("")
    lines.append("【输出要求】")
    lines.append("只输出一个 JSON 对象，不要任何前言、解释或代码块包裹。格式：")
    lines.append(
        '{"decision":"allow|ask|deny","comment":"不超过 120 汉字的一句话，'
        '必须同时说明：实际执行了什么、成功后会造成什么后果、命中了哪条规则"}'
    )
    text = "\n".join(lines)
    if len(text) > _MAX_INPUT:
        text = text[:_MAX_INPUT] + "\n…（输入已截断）"
    return text


def _extract_json(text: str) -> dict | None:
    """从模型回复里抠出 JSON。

    先找 ```json 代码块，再找第一个平衡的大括号 —— 模型经常把 JSON
    和其它说明混在一起输出。
    """
    body = (text or "").strip()
    if not body:
        return None
    for block in re.findall(r"```(?:json)?\s*(.+?)```", body, flags=re.S):
        try:
            obj = json.loads(block.strip())
            if isinstance(obj, dict):
                return obj
        except ValueError:
            continue
    start, end = body.find("{"), body.rfind("}")
    if start >= 0 and end > start:
        try:
            obj = json.loads(body[start:end + 1])
            if isinstance(obj, dict):
                return obj
        except ValueError:
            return None
    return None


def parse_verdict(raw: str) -> dict:
    """解析裁决结果。

    **解析失败一律 fail-closed**（deny）—— 这是本模块最关键的一条。
    ARTEX 因为 1024 token 截断导致 JSON 解析失败、按失败策略**放行**，
    那是 fail-open 漏洞：模型没说话 = 允许执行。
    我们反过来：模型没给出有效裁决 = 拒绝执行。
    代价是偶尔误伤正常操作，收益是绝不会因为模型抽风就放行破坏性动作。
    """
    obj = _extract_json(raw)
    if not obj:
        return {
            "decision": DENY,
            "comment": "复核模型未给出可解析的裁决，按保守策略拒绝（fail-closed）",
            "parsed": False,
        }
    decision = str(obj.get("decision") or "").strip().lower()
    if decision not in DECISIONS:
        return {
            "decision": DENY,
            "comment": f"裁决值非法（{decision or '空'}），按保守策略拒绝（fail-closed）",
            "parsed": False,
        }
    comment = str(obj.get("comment") or "").strip()[:_MAX_COMMENT]
    if not comment:
        # 没有 comment 的裁决不可复核 —— 拒绝
        return {
            "decision": DENY,
            "comment": "裁决缺少说明（comment 为空），无法复核，按保守策略拒绝",
            "parsed": False,
        }
    return {"decision": decision, "comment": comment, "parsed": True}


def record_verdict(
    project_id: str,
    task_id: str,
    action: str,
    model_input: str,
    verdict: dict,
    agent_id: str = "",
    agent_name: str = "",
    raw: str = "",
) -> str:
    """留痕：实际模型输入 + 指纹 + 裁决结果。

    自动放行也要留痕 —— 否则事后无法解释「为什么这次没拦」。
    """
    verdict_id = db.new_id("vg")
    db.x(
        "INSERT INTO verdict_log(id,project_id,task_id,action,agent_id,agent_name,decision,"
        "comment,input_sha256,input_text,raw_output,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            verdict_id, project_id or "", task_id or "", action,
            agent_id or "", agent_name or "",
            verdict.get("decision") or DENY,
            (verdict.get("comment") or "")[:500],
            _fingerprint(model_input),
            (model_input or "")[:8000],
            (raw or "")[:4000],
            db.now(),
        ),
    )
    return verdict_id


def list_verdicts(project_id: str = "", limit: int = 100) -> list[dict]:
    if project_id:
        rows = db.q(
            "SELECT id,project_id,task_id,action,agent_id,agent_name,decision,comment,"
            "input_sha256,created_at FROM verdict_log WHERE project_id=? "
            "ORDER BY created_at DESC LIMIT ?",
            (project_id, max(1, int(limit or 100))),
        )
    else:
        rows = db.q(
            "SELECT id,project_id,task_id,action,agent_id,agent_name,decision,comment,"
            "input_sha256,created_at FROM verdict_log ORDER BY created_at DESC LIMIT ?",
            (max(1, int(limit or 100)),),
        )
    return rows


def get_verdict(verdict_id: str) -> dict | None:
    """取完整裁决详情（含实际模型输入，可展开核对）。"""
    row = db.q1("SELECT * FROM verdict_log WHERE id=?", (verdict_id,))
    if not row:
        return None
    item = dict(row)
    item["input_text"] = db.jloads(item.get("input_text"), "") or item.get("input_text") or ""
    # input_text 存的是纯文本，不是 JSON —— jloads 会失败，兜底用原值
    raw = db.q1("SELECT input_text FROM verdict_log WHERE id=?", (verdict_id,))
    item["input_text"] = (raw or {}).get("input_text") or ""
    return item


def stats(project_id: str = "") -> dict:
    """裁决统计：各结论的计数（供配置页展示）。"""
    if project_id:
        rows = db.q(
            "SELECT decision, COUNT(*) AS n FROM verdict_log WHERE project_id=? GROUP BY decision",
            (project_id,),
        )
    else:
        rows = db.q("SELECT decision, COUNT(*) AS n FROM verdict_log GROUP BY decision")
    by = {r["decision"]: r["n"] for r in rows}
    return {
        "total": sum(by.values()),
        "allow": by.get(ALLOW, 0),
        "ask": by.get(ASK, 0),
        "deny": by.get(DENY, 0),
    }


# -------- 实际复核（复用外部 Agent 通道）--------

def enabled() -> bool:
    """复核门是否开启（默认关 —— 它要额外消耗一次模型调用）。"""
    return bool(db.setting_bool("security.model_review.enabled", False))


def _judge_agent() -> dict | None:
    """挑一个做复核的 Agent。

    优先用声明了 `security_review` 能力的；没有就退回在线的 http 型 Agent ——
    平台没有内置 LLM 客户端，复核必须由用户的 Agent 执行。
    """
    from . import registry

    agents = registry.list_agents()
    for a in agents:
        caps = {str(c).strip().lower() for c in (a.get("capabilities") or [])}
        if "security_review" in caps and a.get("status") in registry.ONLINE_STATES:
            return a
    for a in agents:
        if (a.get("kind") or "").lower() == "http" and a.get("status") in registry.ONLINE_STATES:
            if (a.get("endpoint") or "").strip():
                return a
    return None


def review(
    task: dict,
    action: str,
    reason: str,
    violations: list[dict] | None = None,
    project: dict | None = None,
) -> dict:
    """跑一次复核，返回 {decision, comment, ...}。

    任何异常都按 **fail-closed** 处理：拿不到裁决 = 拒绝。
    """
    model_input = build_input(task, action, reason, violations, project)
    agent = _judge_agent()
    if not agent:
        return {
            "decision": DENY,
            "comment": "没有可用的复核 Agent（需声明 security_review 能力或为在线 http 型），按保守策略拒绝",
            "parsed": False,
            "input_sha256": _fingerprint(model_input),
            "model_input": model_input,
        }

    endpoint = (agent.get("endpoint") or "").strip()
    body = json.dumps({
        "task": {
            "id": task.get("id") or "",
            "title": task.get("title") or "",
            "capability": action,
            "description": model_input,
        },
        "context": {
            "role": "security_review",
            "instruction": (
                "你是安全复核员。只输出一个 JSON："
                '{"decision":"allow|ask|deny","comment":"..."}。'
                "comment 必须说明：实际执行了什么、成功后会造成什么后果、命中了哪条规则。"
                "不要输出任何前言、解释或代码块包裹。"
            ),
            "input": model_input,
        },
        "agent": {"id": agent["id"], "name": agent["name"]},
    }, ensure_ascii=False).encode("utf-8")

    import urllib.error
    import urllib.request

    req = urllib.request.Request(
        endpoint, data=body,
        headers={"Content-Type": "application/json", "User-Agent": "RabbitAgents/0.1 (+authorized-assessment)"},
        method="POST",
    )
    raw = ""
    try:
        # 不走环境代理：本机 Agent 常在 127.0.0.1，走代理必然连不上
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace") or "{}")
        raw = str(data.get("output") or data.get("raw") or "")
    except Exception as exc:  # noqa: BLE001 - 复核失败一律 fail-closed
        return {
            "decision": DENY,
            "comment": f"复核 Agent 不可达或返回异常（{type(exc).__name__}），按保守策略拒绝",
            "parsed": False,
            "input_sha256": _fingerprint(model_input),
            "model_input": model_input,
        }

    verdict = parse_verdict(raw)
    verdict["input_sha256"] = _fingerprint(model_input)
    verdict["model_input"] = model_input
    verdict["judge_agent_id"] = agent["id"]
    verdict["judge_agent_name"] = agent["name"]
    verdict["raw"] = raw
    return verdict


def review_and_log(
    task: dict,
    action: str,
    reason: str,
    violations: list[dict] | None = None,
    project: dict | None = None,
) -> dict:
    """复核 + 留痕。返回含 verdict_id 的裁决结果。"""
    verdict = review(task, action, reason, violations, project)
    verdict_id = record_verdict(
        project_id=(project or {}).get("id") or task.get("project_id") or "",
        task_id=task.get("id") or "",
        action=action,
        model_input=verdict.get("model_input") or "",
        verdict=verdict,
        agent_id=verdict.get("judge_agent_id") or "",
        agent_name=verdict.get("judge_agent_name") or "",
        raw=verdict.get("raw") or "",
    )
    verdict["verdict_id"] = verdict_id
    return verdict
