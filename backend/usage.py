"""Token 用量归一：把各家执行器五花八门的用量字段压成同一个口径。

为什么需要这一层
----------------
平台自己不算 token —— 真正烧 token 的是外部 CLI（claude / dsh / pi / codex）。
它们各自在事件流里报用量，字段名互不相同：

    claude     input_tokens / output_tokens / cache_read_input_tokens
               / cache_creation_input_tokens
    codex      input_tokens / output_tokens / cached_input_tokens
    gemini     stats: promptTokenCount / candidatesTokenCount / totalTokenCount
    deepseek   prompt_tokens / completion_tokens / prompt_cache_hit_tokens
    通用        prompt_tokens / completion_tokens / total_tokens

直接把它们混着显示，同一个数字在不同 Agent 身上含义并不一样，所以这里
**只做归一，不做估算**。

口径定死为三个数 + 一个总额
--------------------------
    prompt      输入
    completion  输出
    cache       缓存读 + 缓存写
    total       prompt + completion（+ cache，仅当缓存不含在输入里时）

缓存要不要另算，取决于执行器的计费口径，这不是能猜的东西：

- Anthropic（claude）：``input_tokens`` **不含**缓存，缓存读写单独报，
  是实打实又处理了一遍的 token，必须加进总数；
- OpenAI / DeepSeek（codex、deepseek）：``prompt_tokens`` 含缓存命中，
  ``prompt_cache_hit_tokens`` / ``cached_input_tokens`` 只是它的子集，
  再加一遍就是重复计数。

判据就一条：出现 ``cache_read_input_tokens`` / ``cache_creation_input_tokens``
这类 Anthropic 专有字段 → 缓存另计；否则按「缓存含在输入里」处理。

**没报就是没报**
----------------
执行器没上报用量时返回 None，界面显示「未上报」——绝不写 0。
把「不知道」显示成「0 token」是最坏的一种错：用户会以为这个任务几乎没花钱，
而真相可能是账单已经涨了一截。这条和 `native_honesty` 的约定一致。
"""
from __future__ import annotations

import math

# 各家的输入字段。顺序即优先级：同一个 provider 只会命中一个，但混着报时
# 取最具体的（input_tokens 是 Anthropic 的原生名，prompt_tokens 是 OpenAI 口径）。
_PROMPT_KEYS = ("input_tokens", "prompt_tokens", "promptTokenCount", "inputTokens", "prompt")
_COMPLETION_KEYS = ("output_tokens", "completion_tokens", "candidatesTokenCount",
                    "outputTokens", "completion", "output")
_TOTAL_KEYS = ("total_tokens", "totalTokenCount", "totalTokens", "total")
# 平铺在 result["data"] 上时只认带 token 语义的键，防止普通业务字段 data.total / data.output 被误计为 token
_STRICT_PROMPT_KEYS = ("input_tokens", "prompt_tokens", "promptTokenCount", "inputTokens")
_STRICT_COMPLETION_KEYS = ("output_tokens", "completion_tokens", "candidatesTokenCount", "outputTokens")
_STRICT_TOTAL_KEYS = ("total_tokens", "totalTokenCount", "totalTokens")
_COST_KEYS = ("cost_usd", "total_cost_usd", "cost", "costUSD")
# Anthropic 专有：出现即说明缓存不含在 input_tokens 里
_CACHE_READ_KEYS = ("cache_read_input_tokens", "cacheReadInputTokens")
_CACHE_WRITE_KEYS = ("cache_creation_input_tokens", "cacheCreationInputTokens")
# OpenAI / DeepSeek 口径：缓存是 prompt 的子集
_CACHE_SUBSET_KEYS = ("cached_input_tokens", "prompt_cache_hit_tokens",
                      "cache_read_tokens", "cached_tokens")


def _num(value) -> int | None:
    """取一个非负整数。认得 "1234"、1234.0、1234；其它一律当没报。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            return None
        return max(0, int(value))
    if isinstance(value, str):
        # 去掉千分位逗号：个别 CLI / 日志会把 1000000 写成 "1,000,000"。
        text = value.strip().replace(",", "")
        if not text:
            return None
        try:
            return max(0, int(float(text)))
        except ValueError:
            return None
    return None


def _pick(raw: dict, keys: tuple[str, ...]) -> int | None:
    for key in keys:
        if key in raw:
            got = _num(raw.get(key))
            if got is not None:
                return got
    return None


def normalize(raw, strict_keys: bool = False) -> dict | None:
    """把一个 usage 字典归一。认不出任何 token 字段就返回 None。

    返回的 dict 里 ``total`` 一定是可用的整数，其余可能为 0。
    """
    if not isinstance(raw, dict) or not raw:
        return None

    prompt = _pick(raw, _STRICT_PROMPT_KEYS if strict_keys else _PROMPT_KEYS)
    completion = _pick(raw, _STRICT_COMPLETION_KEYS if strict_keys else _COMPLETION_KEYS)
    total_given = _pick(raw, _STRICT_TOTAL_KEYS if strict_keys else _TOTAL_KEYS)

    # 三个数一个都没有 → 这份「usage」里没有用量信息（不要拿它去算 0）
    if prompt is None and completion is None and total_given is None:
        return None

    prompt = prompt or 0
    completion = completion or 0

    anon = any(k in raw for k in _CACHE_READ_KEYS) or any(k in raw for k in _CACHE_WRITE_KEYS)
    if anon:
        cache_read = _pick(raw, _CACHE_READ_KEYS) or 0
        cache_write = _pick(raw, _CACHE_WRITE_KEYS) or 0
        cache_in_prompt = False
    else:
        cache_read = _pick(raw, _CACHE_SUBSET_KEYS) or 0
        cache_write = 0
        cache_in_prompt = True

    cache = cache_read + cache_write
    # 执行器自己给了 total 就信它（它最清楚自己的计费口径），否则按上面的规则算
    total = total_given if total_given is not None else (
        prompt + completion + (0 if cache_in_prompt else cache)
    )
    # 给了 total 但小于分项之和，说明字段语义对不上，宁可改用分项之和：
    # 显示一个「总数小于输入」的数只会让人以为统计坏了。
    if total < prompt + completion:
        total = prompt + completion

    cost = None
    for key in _COST_KEYS:
        if key in raw:
            try:
                cost = float(raw[key])
            except (TypeError, ValueError):
                cost = None
            if cost is not None:
                break

    return {
        "prompt": prompt,
        "completion": completion,
        "cache": cache,
        "cache_read": cache_read,
        "cache_write": cache_write,
        "cache_in_prompt": cache_in_prompt,
        "total": total,
        "cost_usd": cost,
    }


def _from_steps(steps) -> dict | None:
    """从过程事件里最后一条「收尾」步骤取用量。

    桥把 CLI 事件流压成步骤序列时，最后那条 ``t == "done"`` 就是收尾，
    用量放在 ``usage``（claude / codex）或 ``stats``（gemini）里 —— 见
    ``tools/bridge_agent.py: summarize_steps``。

    取**最后**一条而不是第一条：一个任务里 CLI 可能因为压缩上下文、
    续传会话等情况报多次用量，最后一次的累计值才是这个任务的总量。
    """
    if not isinstance(steps, list):
        return None
    found = None
    for step in steps:
        if not isinstance(step, dict) or step.get("t") != "done":
            continue
        for key in ("usage", "stats"):
            got = normalize(step.get(key)) if isinstance(step.get(key), dict) else None
            if got:
                if got.get("cost_usd") is None:
                    try:
                        got["cost_usd"] = float(step["cost"])
                    except (KeyError, TypeError, ValueError):
                        pass
                found = got
    return found


def from_result(result) -> dict | None:
    """从一次执行回报里取用量。取不到返回 None（界面显示「未上报」）。

    按「哪份最权威」排优先级：

    1. ``result.usage`` —— Worker 显式报的顶层用量，最可信；
    2. ``result.data.usage`` / ``token_usage`` —— 桥归一后放进 data 的；
    3. ``result.data`` 本身带 token 字段 —— 有的 Worker 直接平铺；
    4. ``result.data.steps`` 里最后一条收尾步骤 —— 现有 4 个桥走的都是这条；
    5. ``result.stats`` —— gemini 口径的兜底。

    只在 ``result.ok`` 明确为 False 时仍然照取 —— 失败也可能已经烧了 token
    （跑到一半被超时杀掉、审查没过），账不能因为失败就不记。
    """
    if not isinstance(result, dict):
        return None

    data = result.get("data") if isinstance(result.get("data"), dict) else {}

    candidates = [
        (result.get("usage"), False),
        (data.get("usage"), False),
        (data.get("token_usage"), False),
        (data.get("usage_stats"), False),
        (result.get("stats"), False),
        (data, True),
    ]
    for cand, strict in candidates:
        got = normalize(cand, strict_keys=strict) if isinstance(cand, dict) else None
        if got:
            return got

    got = _from_steps(data.get("steps"))
    if got:
        return got

    # 只有单价没有 token 数（老桥只回 cost_usd）：给出价格，token 仍是未知。
    # 这不是「用量」—— 返回 None，价格由调用方单独取（见 cost_of）。
    return None


def cost_of(result) -> float | None:
    """只要钱。用于「有费用但没 token 数」的降级场景。"""
    if not isinstance(result, dict):
        return None
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    for src in (result, data):
        for key in _COST_KEYS:
            if key in src:
                try:
                    return float(src[key])
                except (TypeError, ValueError):
                    continue
    return None


def model_of(result) -> str:
    """执行这次用的模型名（能取到就取，取不到空串 —— 不猜）。"""
    if not isinstance(result, dict):
        return ""
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    for src in (data, result):
        for key in ("model", "model_name", "modelName"):
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:80]
    for step in data.get("steps") or []:
        if isinstance(step, dict) and step.get("t") == "init" and step.get("model"):
            return str(step["model"])[:80]
    return ""


def fmt(n) -> str:
    """人类可读的 token 数（后端日志/报告用；前端有自己的 fmtTok）。"""
    try:
        num = int(n or 0)
    except (TypeError, ValueError):
        return "0"
    if num >= 1_000_000:
        return f"{num / 1_000_000:.2f}M"
    if num >= 1_000:
        return f"{num / 1_000:.1f}k"
    return str(num)
