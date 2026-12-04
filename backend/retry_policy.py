"""五层重试策略。

ARTEX 的做法
--------
一次模型调用的失败由内到外经过五层重试：

1. **建连重试**（SDK 层）      连接失败/超时
2. **空响应重试**（SDK 层）    连上了但返回空
3. **同 provider 安全窗口**    端点刚失败过，先等一会儿再打
4. **轮询熔断**（进程级）      连续失败到阈值，暂停轮询
5. **意图重跑**（每条意图收尾） 整条意图重来一次

每层的**次数与间隔都可配**（原先全是写死的常量，遇到脾气各异的中转站只能改代码）。
配置语义：次数 0 = 内置默认 / -1 = 关掉这层 / >0 = 该值；
间隔 0 = 原本的指数退避 / >0 = 固定间隔。

平台的对应实现
----------
平台的重试发生在**任务层**（任务失败 → 换 Agent 重来），不是模型调用层。
所以这里的五层按「失败原因」分类，对应到不同的处置：

| 层 | 失败特征 | 处置 |
|---|---|---|
| connect | Agent 不可达（URLError/timeout） | 换 Agent 重试 |
| empty | 连上了但输出为空 | 换 Agent 重试 |
| provider | 同一端点连续失败 | 冷却后再试该端点 |
| circuit | 同一端点失败超阈值 | 熔断该端点，暂时跳过 |
| intent | 计划本身有问题 | 重新规划（走 replanner） |

为什么要分层
--------
不分类的话，所有失败都走同一条路：换个 Agent 重来。
但「Agent 挂了」和「计划不对」要区别对待 —— 前者该换人，后者该重规划。
分类之后，重试策略可以对症下药，也便于在界面上说清「为什么又试了」。

配置
----
全部走 settings，**热生效**（每次读，不缓存）：
- ``retry.connect.max_attempts`` / ``retry.connect.interval``
- ``retry.empty.max_attempts`` / ``retry.empty.interval``
- ``retry.provider.cooldown_seconds``
- ``retry.circuit.threshold`` / ``retry.circuit.cooldown_seconds``
- ``retry.intent.max_attempts``
"""
from __future__ import annotations

import time
from collections import defaultdict

from . import db

# 失败分类
CONNECT = "connect"      # Agent 不可达
EMPTY = "empty"          # 连上了但没产出
PROVIDER = "provider"    # 端点侧问题（5xx / 限流 / 空转）
CIRCUIT = "circuit"      # 熔断
INTENT = "intent"        # 计划/意图本身的问题

LAYERS = (CONNECT, EMPTY, PROVIDER, CIRCUIT, INTENT)

# 各类失败的默认重试次数（0 表示用这里的内置默认）
_DEFAULTS = {
    "retry.connect.max_attempts": "2",
    "retry.connect.interval": "0",
    "retry.empty.max_attempts": "1",
    "retry.empty.interval": "0",
    # ⚠️ 这两层早先漏配 max_attempts，attempts_for() 返回 0，
    # 于是任何归到 provider（也是 classify 的默认兜底）的失败
    # 在 replanner 里 attempt>=0 立刻判「已达重试上限（0 次）」——
    # 一次改派机会都没有。截图里那句就是这么来的。
    "retry.provider.max_attempts": "2",
    "retry.provider.cooldown_seconds": "60",
    "retry.circuit.max_attempts": "1",
    "retry.circuit.threshold": "5",
    "retry.circuit.cooldown_seconds": "300",
    "retry.intent.max_attempts": "2",
}

# 端点失败计数（熔断用）。进程内状态 —— 熔断本来就是进程级语义。
_ENDPOINT_FAILS: dict[str, int] = defaultdict(int)
# 端点冷却到期时间
_ENDPOINT_COOLDOWN: dict[str, float] = {}


def _setting(key: str, default: str = "") -> str:
    return str(db.get_setting(key, default) or default)


def _int_setting(key: str, fallback: int) -> int:
    raw = _setting(key, "")
    if raw == "":
        return fallback
    try:
        return int(raw)
    except (TypeError, ValueError):
        return fallback


def classify(reason: str, error_type: str = "") -> str:
    """把失败归到五层之一。

    判据按「症状」而非「组件」—— 同一个错误在不同层可能有不同含义，
    但症状是稳定的：连不上 / 连上了没话说 / 服务端报错 / 计划不对。
    """
    text = f"{error_type} {reason}".lower()
    # 执行者不适配：当前 Agent 没有这个能力的实现，正确处置是**改派**，
    # 不是重试也不是判死。归到 CONNECT（换人层）。
    # 早先落到默认的 PROVIDER，配上 provider.max_attempts=0 的漏配，
    # 结果是「一次都不改派就失败」。
    if any(k in text for k in ("的工具实现", "not_implemented", "请改派具备该能力",
                               "不能算完成", "改派具备该能力")):
        return CONNECT
    # 连不上。中文也要覆盖 —— 引擎生成的错误文案里中文很常见
    # （"请求超时" / "不可达"），漏了会被误判成 provider，走错处置。
    if any(k in text for k in ("urlerror", "timeout", "timed out", "connectionrefused",
                               "connectionreset", "unreachable", "agentoffline",
                               "不可达", "超时", "连接失败", "连不上", "拒绝连接")):
        return CONNECT
    # 空产出
    if any(k in text for k in ("empty", "空响应", "无输出", "没有输出", "返回为空")):
        return EMPTY
    # 端点侧问题
    if any(k in text for k in ("500", "502", "503", "429", "rate limit", "限流",
                               "overloaded", "busy", "service unavailable")):
        return PROVIDER
    # 计划/意图问题（关键词最弱，放最后）
    if any(k in text for k in ("计划", "plan", "意图", "intent", "无法使用", "解析失败",
                               "invalid plan", "依赖不存在", "环")):
        return INTENT
    return PROVIDER


def attempts_for(layer: str) -> int:
    """某层允许的重试次数。-1 表示这层被关掉。"""
    key = f"retry.{layer}.max_attempts"
    raw = _setting(key, _DEFAULTS.get(key, "0"))
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = 0
    if value == 0:
        try:
            value = int(_DEFAULTS.get(key, "0"))
        except (TypeError, ValueError):
            value = 1
    return value


def interval_for(layer: str) -> int:
    """某层的重试间隔（秒）。0 = 用指数退避。"""
    key = f"retry.{layer}.interval"
    raw = _setting(key, _DEFAULTS.get(key, "0"))
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


def backoff(attempt: int, base: float = 2.0, cap: float = 60.0) -> float:
    """指数退避间隔（秒）。第 1 次重试等 base 秒，之后翻倍。"""
    n = max(1, int(attempt or 1))
    return min(cap, base * (2 ** (n - 1)))


def should_retry(layer: str, attempt: int) -> bool:
    """这一层还允许再试吗。"""
    limit = attempts_for(layer)
    if limit < 0:
        return False
    return int(attempt or 0) < limit


def next_delay(layer: str, attempt: int) -> float:
    """下一次重试前该等多久（秒）。"""
    fixed = interval_for(layer)
    if fixed > 0:
        return float(fixed)
    return backoff(attempt)


def note_failure(endpoint: str) -> None:
    """记一次端点失败（熔断计数）。"""
    if endpoint:
        _ENDPOINT_FAILS[endpoint] += 1


def note_success(endpoint: str) -> None:
    """端点成功 → 清掉计数与冷却。"""
    if endpoint:
        _ENDPOINT_FAILS.pop(endpoint, None)
        _ENDPOINT_COOLDOWN.pop(endpoint, None)


def circuit_open(endpoint: str) -> bool:
    """这个端点是否处于熔断状态（暂时别打了）。"""
    if not endpoint:
        return False
    until = _ENDPOINT_COOLDOWN.get(endpoint)
    if until and until > time.time():
        return True
    if until:
        # 冷却已过，可以再试 —— 但连续失败次数保留，再失败一次就重新熔断
        _ENDPOINT_COOLDOWN.pop(endpoint, None)
    return False


def trip_circuit(endpoint: str) -> bool:
    """失败次数达阈值 → 熔断。返回是否真的熔断了。"""
    if not endpoint:
        return False
    threshold = _int_setting("retry.circuit.threshold", 5)
    if threshold <= 0:
        return False
    if _ENDPOINT_FAILS.get(endpoint, 0) < threshold:
        return False
    cooldown = _int_setting("retry.circuit.cooldown_seconds", 300)
    _ENDPOINT_COOLDOWN[endpoint] = time.time() + max(0, cooldown)
    return True


def provider_cooldown(endpoint: str) -> float:
    """端点侧冷却剩余秒数。"""
    if not endpoint:
        return 0.0
    until = _ENDPOINT_COOLDOWN.get(endpoint)
    if not until:
        return 0.0
    return max(0.0, until - time.time())


def reset() -> None:
    """清空端点状态（配置变更或人工恢复时用）。"""
    _ENDPOINT_FAILS.clear()
    _ENDPOINT_COOLDOWN.clear()


def describe() -> dict:
    """给配置页展示的当前策略快照。"""
    return {
        "layers": {
            layer: {
                "max_attempts": attempts_for(layer),
                "interval": interval_for(layer),
            }
            for layer in LAYERS
        },
        "circuit": {
            "threshold": _int_setting("retry.circuit.threshold", 5),
            "cooldown_seconds": _int_setting("retry.circuit.cooldown_seconds", 300),
        },
        "provider_cooldown_seconds": _int_setting("retry.provider.cooldown_seconds", 60),
        "endpoints": {
            ep: {
                "fails": n,
                "cooldown_left": round(provider_cooldown(ep), 1),
                "open": circuit_open(ep),
            }
            for ep, n in _ENDPOINT_FAILS.items()
        },
    }
