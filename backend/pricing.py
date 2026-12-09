"""DeepSeek 官方价目表（人民币元 / 百万 tokens）。

数据来源：https://api-docs.deepseek.com/zh-cn/quick_start/pricing
抓取日期：2026-11-16

峰谷定价：北京时间工作日 9:00-12:00、14:00-18:00 为高峰，其余为空闲。
空闲时段价格 = 高峰的一半。周末与法定节假日全天按空闲计。
节假日表维护到 2026 年底，跨年需更新 HOLIDAYS。调休上班的周末也列在里面
（虽然落在周末，但按官方规则要算工作日，is_peak 会按调休日走峰段）。

模型名归一化：旧名 deepseek-v4-flash / deepseek-v4-flash[1m] 都按
deepseek-flash 计费（官方文档 (1) 明确说明旧模型已下线、按 Flash 价）。
"""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

from . import config, db

# 价格表按北京时间（UTC+8）划峰谷，不跟随本机时区或夏令时。
_CST = timezone(timedelta(hours=8))

# model → (缓存命中输入, 未命中输入, 输出)  单位：元 / 百万 tokens，高峰价
PEAK = {
    "deepseek-flash": (0.04, 2.0, 8.0),
    "deepseek-v4-pro": (0.30, 9.0, 27.0),
}
OFF_PEAK = {k: tuple(v / 2 for v in vals) for k, vals in PEAK.items()}

# 峰段（北京时间）
PEAK_WINDOWS = ((time(9, 0), time(12, 0)), (time(14, 0), time(18, 0)))

# 2026 年中国法定节假日（含调休放假）。按官方「中国法定节假日全天空闲」。
# 调休上班的周末不放进这里 —— 那些日子虽然原本是周末，但要按工作日走峰段，
# is_peak() 里的 WORK_WEEKENDS 单独处理。
HOLIDAYS = {
    "2026-01-01", "2026-01-02", "2026-01-03",
    "2026-02-15", "2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19",
    "2026-02-20", "2026-02-21", "2026-02-22", "2026-02-23",
    "2026-04-04", "2026-04-05", "2026-04-06",
    "2026-05-01", "2026-05-02", "2026-05-03", "2026-05-04", "2026-05-05",
    "2026-06-19", "2026-06-20", "2026-06-21",
    "2026-09-25", "2026-09-26", "2026-09-27",
    "2026-10-01", "2026-10-02", "2026-10-03", "2026-10-04",
    "2026-10-05", "2026-10-06", "2026-10-07", "2026-10-08",
}

# 调休上班的周末（按工作日走峰段）
WORK_WEEKENDS = {
    "2026-02-14", "2026-02-28", "2026-04-26", "2026-05-09",
    "2026-09-20", "2026-10-10",
}


def normalize_model(model: str) -> str:
    """把历史模型名归一到价目表里的 key。"""
    name = str(model or "").strip().lower()
    if not name:
        return ""
    if "v4-pro" in name or name.startswith("deepseek-pro"):
        return "deepseek-v4-pro"
    if ("flash" in name or name.startswith("deepseek-chat")):
        return "deepseek-flash"
    return ""


def is_peak(ts: str) -> bool:
    """按北京时间判断是否高峰。

    优先级：法定节假日（全天空闲） > 调休上班的周末（按工作日） >
    普通周末（全天空闲） > 工作日的峰谷时段。
    """
    try:
        raw = str(ts or "").strip()
        # `2026-04-15T01:00:00Z` 是 UTC：直接替换成 "+08:00" 是错的
        # （它只是换标签，不换时间：UTC 01:00 实际是北京 09:00 峰段，
        # 旧写法会把它当北京 01:00 算空闲）。这里先归一到 UTC+8 再判。
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00") if raw.endswith("Z") else raw)
        if dt.tzinfo is not None:
            dt = dt.astimezone(_CST)
    except (ValueError, TypeError):
        return True  # 时间解析不了时按高峰（保守）
    day = dt.date().isoformat()
    if day in HOLIDAYS:
        return False
    if day in WORK_WEEKENDS:
        pass  # 调休上班，继续走峰谷判断
    elif dt.weekday() >= 5:
        return False
    t = dt.timetz().replace(tzinfo=None)
    return any(a <= t < b for a, b in PEAK_WINDOWS)


def price_row(ts: str, model: str, prompt: int, completion: int,
              cache_hit: int = 0) -> dict:
    """按官方价目表算一条用量的人民币价格。

    cache_hit 默认 0：llm_usage 表没有缓存命中分项，按「全部未命中」算
    —— 这是 conservative 上限，实际账单只会更低。
    """
    key = normalize_model(model)
    assumed = False
    if not key:
        # 早期桥没上报型号（llm_usage.model 为空）：那批调用都发生在
        # DeepSeek 账户上，按 Flash 计价兜底，并在结果里标记估算。
        key, assumed = "deepseek-flash", True
    table = PEAK if is_peak(ts) else OFF_PEAK
    hit_rate, miss_rate, out_rate = table[key]
    miss = max(0, int(prompt or 0) - int(cache_hit or 0))
    cny = (int(cache_hit or 0) * hit_rate + miss * miss_rate
           + int(completion or 0) * out_rate) / 1_000_000
    return {
        "ok": True,
        "model": key,
        "assumed": assumed,
        "window": "高峰" if is_peak(ts) else "空闲",
        "cny": round(cny, 4),
        "cache_hit": int(cache_hit or 0),
        "miss": miss,
        "completion": int(completion or 0),
    }


def total_cny(project_id: str | None = None) -> dict:
    """汇总 llm_usage 的人民币口径。"""
    where, args = "", []
    if project_id:
        where, args = "WHERE project_id=?", [project_id]
    rows = db.q(f"SELECT ts,model,prompt_tokens,completion_tokens,cost_usd FROM llm_usage {where}", args)
    total = 0.0
    priced = assumed = 0
    by_model: dict[str, float] = {}
    for r in rows:
        p = price_row(r["ts"], r["model"], r["prompt_tokens"] or 0, r["completion_tokens"] or 0)
        if p["ok"]:
            total += p["cny"]
            priced += 1
            if p.get("assumed"):
                assumed += 1
            by_model[p["model"]] = by_model.get(p["model"], 0) + p["cny"]
    return {
        "cny": round(total, 2),
        "rows": priced,
        "assumed": assumed,
        "by_model": {k: round(v, 2) for k, v in by_model.items()},
        "source": "DeepSeek 官方价目表 2026-11-16 · 缓存未命中口径 · 峰谷按北京时间",
    }
