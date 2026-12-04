"""外部能力情报：把「每个 CLI 在渗透测试里到底能干什么」带进规划。

为什么需要这一层（2026-11-13）
--------------------------------
之前主 Agent 研判能力只看两样东西：`bridges.json` 里用户自己写的 strengths，
以及平台实测的成功率 / 耗时。前者是简历自评，后者是历史成绩单 —— 都回答不了
「这个 CLI 在渗透测试各阶段实际能承载什么」。真实跑出来的偏差是：本机把 dsh
写成「渗透执行主力、真实 TCP 扫描」，而官方定位其实是插件化通用 coding agent
harness（开发者预览版、未经安全审计），并不自带任何安全测试能力。

本模块按 **provider** 维护一份 `agent_profiles.json`：针对渗透测试的六个阶段
（侦察 / 暴露面 / 认证会话 / 输入验证 / 静态审读 / 复核汇总）逐项给出适配度、
能与不能、风险约束和来源。在 `build_prompt` 时注入花名册，要求主 Agent
在 `agent_assessment` 里引用来源。查不到资料的 provider 就明说，不编。

**这是一次性调研结论，不是每次规划都联网。** 资料由人工联网核实后写死在仓库里，
运行时只读本地文件。`refresh_official()` 只是给维护者手动更新摘要用的离线工具，
不在规划链路里、也不在界面上，调用与否都不影响研判。
"""
from __future__ import annotations

import json
import os
import re
import threading
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROFILES_PATH = ROOT / "agent_profiles.json"
BRIDGES_PATH = ROOT.parent / "bridges.json"

_lock = threading.Lock()
_cache: dict | None = None
_cache_mtime: float = -1.0

# 名字里出现这些关键词时，即使 bridges.json 里没有也能兜住 provider
_KEYWORDS = (
    ("codebuddy", "codebuddy"), ("workbuddy", "codebuddy"),
    ("deepseek harness", "dsh"), ("dsh", "dsh"),
    ("claude", "claude"), ("pi agent", "pi"), ("pi ", "pi"),
    ("codex", "codex"), ("gemini", "gemini"),
)


def load() -> dict:
    """读档案；按 mtime 缓存，改文件后下一次规划自动生效。"""
    global _cache, _cache_mtime
    try:
        mtime = PROFILES_PATH.stat().st_mtime
    except OSError:
        return {"version": 0, "profiles": {}}
    with _lock:
        if _cache is not None and mtime == _cache_mtime:
            return _cache
        try:
            _cache = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
            _cache_mtime = mtime
        except (OSError, ValueError):
            return {"version": 0, "profiles": {}}
        return _cache


def _bridge_providers() -> dict[str, str]:
    """终端名 → provider。bridges.json 是本机角色配置的权威来源。"""
    out: dict[str, str] = {}
    try:
        cfg = json.loads(BRIDGES_PATH.read_text(encoding="utf-8"))
        for t in cfg.get("terminals") or []:
            if t.get("name") and t.get("provider"):
                out[str(t["name"]).strip().lower()] = str(t["provider"]).strip().lower()
    except (OSError, ValueError):
        pass
    return out


def provider_for(name: str) -> str:
    text = str(name or "").strip().lower()
    if not text:
        return ""
    hit = _bridge_providers().get(text)
    if hit:
        return hit
    for key, provider in _KEYWORDS:
        if key in text:
            return provider
    return ""


def profile(provider: str) -> dict | None:
    if not provider:
        return None
    return (load().get("profiles") or {}).get(provider)


def _fmt_list(items, limit: int = 4) -> str:
    rows = [str(x).strip() for x in (items or []) if str(x).strip()]
    return "；".join(rows[:limit])


def sources_for(agents: list[dict]) -> list[str]:
    """本次花名册实际用到的公开来源，供事件流 / 界面追溯。"""
    out: list[str] = []
    for provider in sorted({provider_for(a.get("name", "")) for a in agents} - {""}):
        p = profile(provider)
        if not p:
            continue
        for s in p.get("sources") or []:
            if isinstance(s, dict) and s.get("url"):
                item = f"{p.get('product')}｜{s.get('title') or '官方资料'}｜{s['url']}"
                if item not in out:
                    out.append(item)
    return out


def _fit_summary(fit: dict) -> str:
    """把六阶段适配度压成一行，避免把规划提示词撑成一张大表。"""
    if not isinstance(fit, dict):
        return ""
    best, avoid, usable = [], [], []
    for phase, verdict in fit.items():
        v = str(verdict or "")
        if "最适合" in v:
            best.append(phase)
        elif "不适合" in v:
            avoid.append(phase)
        else:
            usable.append(phase)
    parts = []
    if best:
        parts.append("最适合：" + "、".join(best))
    if usable:
        parts.append("可用/有条件：" + "、".join(usable))
    if avoid:
        parts.append("不适合：" + "、".join(avoid))
    return " ｜ ".join(parts)


def intel_block(agents: list[dict]) -> str:
    """生成注入 build_prompt 的「各终端渗透测试能力评估」段落。

    资料是**一次性联网核实后写进仓库的静态档案，运行时不联网、不搜索**。
    只输出本次花名册真正用到的 provider；同一 CLI 配了多个终端角色时
    只讲一次，但把终端名都列出来，避免主 Agent 以为漏了谁。
    """
    if not agents:
        return ""
    data = load()
    profiles = data.get("profiles") or {}
    groups: dict[str, list[str]] = {}
    unknown: list[str] = []
    for a in agents:
        name = str(a.get("name") or "").strip()
        provider = provider_for(name)
        if provider and provider in profiles:
            groups.setdefault(provider, []).append(name)
        else:
            unknown.append(name)

    if not groups and not unknown:
        return ""

    lines = [
        "",
        f"【外部能力情报 · 各终端渗透测试能力评估 · 一次性联网核实 {data.get('verified_at') or '日期未标注'}，运行时不联网】",
        "下面评估的是「在渗透测试各阶段，这个 CLI 能承载什么、不能承载什么」，"
        "依据是厂商公开资料，不是本机自述，也不是平台历史战绩。",
        "研判时先按这个能力边界选人，再结合本机 accept 权限与角色定位；冲突时以本评估为准，并在研判里点出来。",
    ]
    for provider, names in groups.items():
        p = profiles[provider]
        # 压缩成 3 行：定位 + 阶段适配 + 能与不能/风险。
        # 长段 summary 和逐条来源不再进提示词（4 个终端要 2700 字），
        # 来源只留 1 条代表，详细档案在 agent_profiles.json 里可查。
        lines += [
            "",
            f"▸ {p.get('product') or provider}｜本机：{'、'.join(names)}｜{p.get('role') or ''}",
            f"   阶段：{_fit_summary(p.get('fit'))}",
            f"   能与不能：{_fmt_list(p.get('strong_at'), 2)}；不支持 {_fmt_list(p.get('weak_at'), 2)}",
            f"   约束：{_fmt_list(p.get('cautions'), 2)}",
        ]
    if unknown:
        lines.append("")
        lines.append(f"▸ 无公开情报：{'、'.join(unknown)} —— 按本机能力自述与实测战绩判断，"
                     "并在研判里注明「缺少公开资料，结论仅基于本机观察」。")
    lines.append("")
    lines.append("写 agent_assessment 时，每条都要在 sources 里引用上面给出的来源；"
                 "不要只复述成功率、耗时或自述标签。研判要落到「这一步属于哪个阶段、为什么这个终端能承载」。")
    return "\n".join(lines)


def _extract_meta(raw: str) -> tuple[str, str]:
    t = re.search(r"<title[^>]*>(.*?)</title>", raw, re.S | re.I)
    title = re.sub(r"\s+", " ", t.group(1)).strip()[:160] if t else ""
    desc = ""
    for pat in (
        r'<meta[^>]+(?:name|property)=["\'](?:description|og:description)["\'][^>]*content=["\']([^"\']+)',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*(?:name|property)=["\'](?:description|og:description)["\']',
    ):
        m = re.search(pat, raw, re.I)
        if m:
            desc = re.sub(r"\s+", " ", m.group(1)).strip()[:240]
            break
    return title, desc


def refresh_official(timeout: float = 4.0) -> dict:
    """运行时按官方链接重新抓取页面摘要，写回档案。

    只更新 title / description 摘要与抓取时间，**不覆盖已核实的能力结论**
    （网页正文不足以推翻人工核实）。单点失败静默跳过，绝不阻断规划。
    """
    from . import catalog  # 延迟导入，避免模块初始化顺序耦合

    data = load()
    profiles = data.get("profiles") or {}
    result: dict[str, dict] = {}
    for entry in catalog.catalog():
        provider = str(entry.get("provider") or "").strip().lower()
        url = str(entry.get("official") or "").strip()
        if not provider or provider not in profiles or not url.startswith(("http://", "https://")):
            continue
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "RabbitAgents/1.0 (+local)"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(200_000).decode("utf-8", errors="replace")
            title, desc = _extract_meta(raw)
            snippet = " / ".join(x for x in (title, desc) if x)
            if snippet:
                profiles[provider]["official_snippet"] = snippet
                profiles[provider]["official_url"] = url
                profiles[provider]["fetched_at"] = __import__("datetime").datetime.now(
                    __import__("datetime").timezone.utc
                ).isoformat(timespec="seconds")
            result[provider] = {"ok": bool(snippet), "url": url, "snippet": snippet[:200]}
        except Exception as exc:  # noqa: BLE001 - 网络失败必须静默降级
            result[provider] = {"ok": False, "url": url, "error": str(exc)[:120]}

    if any(r.get("ok") for r in result.values()):
        tmp = PROFILES_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, PROFILES_PATH)
        global _cache, _cache_mtime
        with _lock:
            _cache = None
            _cache_mtime = -1.0
    return result
