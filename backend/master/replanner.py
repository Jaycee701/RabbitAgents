"""Replanner：失败后的动态调整决策。

三种动作：
- retry   同一 Agent 重试（可恢复错误：超时、临时网络问题）
- reassign 改派其它 Agent（Agent 掉线、能力不符）
- fail    放弃并标记失败（已达重试上限或不可恢复）
"""
from __future__ import annotations

from .. import db, registry, retry_policy
from ..events import bus

# 不可恢复错误：重试、改派、重规划全都没用，只会重复烧钱/耗时。
#
# 2026-11-17 实测：某项目「版本到 CVE」「响应头复核」各重试 5 次，
# 每次 0 秒失败，错误文本是「DeepSeek 账户余额不足（key 本身有效）」——
# 而这里当时只有「权限/授权范围/缺少目标」三个词，扣不上，于是白跑 10 次。
#
# 收录标准（严格）：**换人、等待、重试都不可能改变结果**的那类。
# 不收录「可能过一会儿就好」的（限流、5xx、超时）——那是 retry_policy 的活。
UNRECOVERABLE = (
    # 授权侧
    "权限", "不在授权范围", "缺少目标", "forbidden",
    # 账户余额/配额：只能等人充值，重试一万次也是同一个错
    "余额不足", "欠费", "额度已用尽", "额度不足",
    "insufficient_balance", "insufficient balance", "quota exceeded",
    "exceeded your current quota", "payment required",
    # 凭据侧：未登录 / 密钥无效，换 Agent 也一样（同一份配置）
    "未登录", "not logged in", "authentication required",
    "unauthorized", "invalid api key", "invalid_api_key",
    # 模型/配置侧
    "model not found", "模型不存在", "未配置模型",
)


def unrecoverable_reason(error_text: str) -> str:
    """命中不可恢复错误时返回一句给人看的处置建议，否则返回空串。

    单独抽出来是为了两件事：便于测试；以及失败时能把「该去做什么」
    直接写进任务错误里 —— 用户看到「余额不足」时最想知道的是去哪儿充。
    """
    text = str(error_text or "")
    low = text.lower()
    probe = f"{text} {low}"
    if not any(token in probe for token in UNRECOVERABLE):
        return ""
    if any(k in probe for k in ("余额不足", "欠费", "insufficient", "quota",
                                "payment required", "额度")):
        return "账户余额/额度不足，充值后可重新排队（重试无效）"
    if any(k in probe for k in ("未登录", "not logged in", "authentication required",
                                "unauthorized", "invalid api key", "invalid_api_key")):
        return "凭据未授权或已失效，先完成登录/更新密钥（重试无效）"
    if any(k in probe for k in ("model not found", "模型不存在", "未配置模型")):
        return "模型配置不可用，先修正模型配置（重试无效）"
    return "不可恢复错误，重试无效"



def decide(task: dict, error: str, attempt: int, tried_agents: list[str]) -> dict:
    """失败后决定：重试 / 改派 / 放弃。

    五层重试策略
    --------------
    失败先按**症状**分类（retry_policy.classify），不同层走不同处置：

    - connect  Agent 不可达      → 换人（别人可能还活着）
    - empty    连上了但没产出    → 换人
    - provider 端点侧问题        → 同端点冷却后再试，别硬打
    - circuit  端点已熔断        → 换人（这个端点暂时别碰）
    - intent   计划/意图本身有问题 → 重规划（换人没用，问题不在人）

    每层的次数与间隔可配（settings，热生效），默认沿用旧行为。
    """
    max_attempts = db.setting_int("orchestrator.max_attempts", 2)
    error_text = (error or "").strip()
    layer = retry_policy.classify(error_text)

    why = unrecoverable_reason(error_text)
    if why:
        # 把处置建议直接写进任务错误里：用户看到「余额不足」时最想知道去哪儿充。
        return {"action": "fail",
                "reason": f"{why}｜原始错误：{error_text[:120]}",
                "layer": layer,
                "permanent": True}

    # ---- 端点熔断：不可用就别硬打，换人 ----
    endpoint = ""
    try:
        agent_row = registry.get_agent(task.get("agent_id") or "")
        endpoint = str((agent_row or {}).get("endpoint") or "")
    except Exception:  # noqa: BLE001
        endpoint = ""
    if endpoint:
        retry_policy.note_failure(endpoint)
        if not retry_policy.circuit_open(endpoint):
            retry_policy.trip_circuit(endpoint)

    # ---- 分层的次数上限 ----
    if layer != retry_policy.INTENT:
        # 非意图类失败走本层的次数上限（配置了就用它，没配置就退回全局）
        layer_limit = retry_policy.attempts_for(layer)
        if layer_limit >= 0 and attempt > layer_limit:
            return {
                "action": "fail",
                "reason": f"{layer} 类失败已达重试上限（{layer_limit} 次）：{error_text[:100]}",
                "layer": layer,
            }

    if layer == retry_policy.PROVIDER and endpoint:
        # 端点侧问题：先冷却，别立刻再打同一端点。
        # 已熔断时**优先换人**：继续把任务塞回坏端点，只会把重试次数烧光，
        # 而旁边健康的 Worker 一直空闲。
        cool = retry_policy.provider_cooldown(endpoint)
        if cool > 0:
            if attempt < max_attempts:
                ranked = [c for c in registry.candidates(task, exclude=tried_agents)
                          if c.get("score")]
                if ranked:
                    best = ranked[0]
                    return {
                        "action": "reassign",
                        "agent_id": best["agent"]["id"],
                        "agent_name": best["agent"]["name"],
                        "reason": (f"端点熔断中（还剩 {int(cool)} 秒），改派 "
                                   f"{best['agent']['name']}：{error_text[:80]}"),
                        "layer": layer,
                    }
            return {
                "action": "retry",
                "reason": f"端点处于冷却中（还剩 {int(cool)} 秒）：{error_text[:80]}",
                "layer": layer,
                "retry_after": int(cool),
            }

    if layer == retry_policy.INTENT:
        # 计划本身不对：换人没用，该重规划
        if attempt < max_attempts:
            return {
                "action": "replan",
                "reason": f"计划本身不可用（第 {attempt} 次），重新规划：{error_text[:100]}",
                "layer": layer,
            }
        return {"action": "fail", "reason": f"重规划 {attempt} 次仍不可用：{error_text[:120]}", "layer": layer}

    if attempt < max_attempts:
        ranked = registry.candidates(task, exclude=tried_agents)
        if ranked and ranked[0].get("score"):
            best = ranked[0]
            return {
                "action": "reassign",
                "agent_id": best["agent"]["id"],
                "agent_name": best["agent"]["name"],
                "reason": f"第 {attempt} 次失败（{error_text[:80]}），改派 {best['agent']['name']}",
                "layer": layer,
            }
        delay = int(retry_policy.next_delay(layer, attempt) or 0)
        return {
            "action": "retry",
            "reason": f"第 {attempt} 次失败（{error_text[:80]}），无更优 Agent，原 Agent 重试",
            "layer": layer,
            # 让下一轮真的等一等：没有这个延迟，退避配置形同虚设，坏任务会
            # 在一次 tick 里把重试次数打满。
            **({"retry_after": delay} if delay > 0 else {}),
        }

    return {"action": "fail", "reason": f"已重试 {attempt} 次仍失败：{error_text[:120]}", "layer": layer}


def record_experience(project_id: str, task: dict, error: str) -> None:
    """把失败经验写进记忆候选（需审核后才生效）。"""
    if not db.setting_bool("memory.auto_capture", True):
        return
    from .. import memory

    memory.capture(
        project_id,
        "experience",
        f"{task.get('capability')} 类任务失败模式：{task.get('title')}",
        f"在目标 {(db.jloads(task.get('payload'), {}) or {}).get('target')} 上执行「{task.get('title')}」失败：{error[:300]}。"
        f"后续规划同类任务时建议先确认目标可达性与工具权限。",
        source=f"task:{task.get('id')}",
        conditions={"capability": task.get("capability"), "auto": True},
    )
    bus.publish(
        "memory.captured",
        "已记录一条失败经验，等待审核",
        project_id=project_id,
        task_id=task.get("id"),
        actor="Memory Manager",
        payload={"kind": "experience"},
    )
