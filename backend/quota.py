"""成本与配额：LLM token 记账、项目预算熔断。

主 Agent 的规划/审查/报告都会调用模型，多 Agent 并行时账单最先失控，
所以把「每次调用花了多少、这个项目还能花多少」做成可查、可断的一等公民。
"""
from __future__ import annotations

from . import db


def record(
    project_id: str | None,
    purpose: str,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    price_in_per_mtok: float = 0.0,
    price_out_per_mtok: float = 0.0,
    task_id: str = "",
    cost_usd: float | None = None,
    total_tokens: int = 0,
) -> float:
    """记一笔用量。

    ``cost_usd`` 给了就用它，不再按单价算 —— 执行器（claude 的
    ``total_cost_usd``）报的是**实际**费用，比我们用单价估算准得多。
    单价只在没拿到实价时当兜底。

    ``task_id`` 让用量能落到具体任务上：项目总额回答「这个项目花了多少」，
    任务总额回答「这活值不值」—— 同一个项目里规划任务和探路任务的成本
    差一个数量级，只有分开记才看得出来。

    ``total_tokens`` 是归一后的**总额**（输入 + 输出 + 缓存读/写，按
    backend/usage.py 的口径）—— 与任务卡上显示的头条数同源，全局「Token 总消耗」
    也用它，避免两个地方口径对不上（见 api.overview / quota.summary）。
    """
    if cost_usd is not None:
        cost = round(max(0.0, float(cost_usd)), 6)
    else:
        cost = (
            max(0, prompt_tokens) / 1_000_000 * max(0.0, price_in_per_mtok)
            + max(0, completion_tokens) / 1_000_000 * max(0.0, price_out_per_mtok)
        )
    db.insert(
        "INSERT INTO llm_usage(ts, project_id, task_id, purpose, model, prompt_tokens, completion_tokens, total_tokens, cost_usd) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (db.now(), project_id, task_id or "", purpose, model,
         int(prompt_tokens), int(completion_tokens), int(total_tokens), round(cost, 6)),
    )
    return cost


def task_tokens(task_id: str) -> int:
    """单个任务的累计 token（llm_usage 口径，跨多次尝试）。

    优先用 ``total_tokens``（归一后的总额，含缓存读/写）；只有它为 0
    （老数据 / 不报总额的执行）才回退到 prompt + completion。
    以前只加 prompt + completion：Anthropic 这类把缓存读写单列的口径会被低计
    5–20 倍，预算熔断形同虚设。
    """
    row = db.q1(
        "SELECT COALESCE(SUM(CASE WHEN total_tokens > 0 THEN total_tokens "
        "ELSE prompt_tokens + completion_tokens END), 0) AS n FROM llm_usage WHERE task_id=?",
        (task_id,),
    )
    return int((row or {}).get("n") or 0)


def project_tokens(project_id: str) -> int:
    row = db.q1(
        "SELECT COALESCE(SUM(CASE WHEN total_tokens > 0 THEN total_tokens "
        "ELSE prompt_tokens + completion_tokens END), 0) AS n FROM llm_usage WHERE project_id=?",
        (project_id,),
    )
    return int((row or {}).get("n") or 0)


def project_cost(project_id: str) -> float:
    row = db.q1("SELECT COALESCE(SUM(cost_usd), 0) AS c FROM llm_usage WHERE project_id=?", (project_id,))
    return round(float((row or {}).get("c") or 0.0), 6)


def budget() -> int:
    return db.setting_int("quota.project_token_budget", 0)


def warn_ratio() -> float:
    """预警阈值：花掉预算的多少比例时提醒（0~1，默认 0.8）。

    独立于熔断：熔断在 100% 直接暂停，预警在 80% 只提示不打断 —— 让操作者
    有时间决定是加预算还是收尾，而不是被一刀切。设为 1 表示只在耗尽时提醒。
    """
    try:
        raw = float(db.get_setting("quota.warn_ratio", "0.8") or 0.8)
    except (TypeError, ValueError):
        return 0.8
    return min(1.0, max(0.0, raw))


def check(project_id: str) -> dict:
    limit = budget()
    spent = project_tokens(project_id)
    ratio = warn_ratio()
    return {
        "budget": limit,
        "spent": spent,
        "remaining": (limit - spent) if limit > 0 else -1,
        "exhausted": bool(limit > 0 and spent >= limit),
        # 预警：达到阈值但未耗尽。budget<=0（零限制模式）时不预警。
        "warning": bool(limit > 0 and spent < limit and spent >= limit * ratio),
        "warn_ratio": ratio,
        "cost_usd": project_cost(project_id),
    }


def summary() -> dict:
    total = db.q1(
        "SELECT COALESCE(SUM(prompt_tokens),0) AS p, COALESCE(SUM(completion_tokens),0) AS c, "
        "COALESCE(SUM(total_tokens),0) AS t, "
        "COALESCE(SUM(cost_usd),0) AS usd, COUNT(*) AS calls FROM llm_usage"
    ) or {}
    by_purpose = db.q(
        "SELECT purpose, COUNT(*) AS calls, COALESCE(SUM(total_tokens),0) AS tokens, "
        "COALESCE(SUM(cost_usd),0) AS usd FROM llm_usage GROUP BY purpose ORDER BY tokens DESC"
    )
    return {
        "prompt_tokens": int(total.get("p") or 0),
        "completion_tokens": int(total.get("c") or 0),
        "total_tokens": int(total.get("t") or 0),
        "cost_usd": round(float(total.get("usd") or 0), 6),
        "calls": int(total.get("calls") or 0),
        "by_purpose": by_purpose,
        "budget_per_project": budget(),
    }
