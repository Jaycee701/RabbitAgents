"""findings（漏洞发现）的结构化契约与归一化。

为什么单独一个模块
==================
以前「发现」只活在外部 Agent 的正文里：桥只回报 `ok/output/data`，
平台落库时 `result.get("findings")` 永远是空 —— 于是

- 报告「关键发现」只能靠正则去猜某张表；
- 严重度统计、去重、证据链、冲突检测全部没有输入；
- 看板说 0 个，正文说 10 个，用户没法判断信谁。

这里定三件事：
1. **形状**：一条 finding 至少要有 title + severity，其余字段可选；
2. **入口**：桥回报的 `findings`、`data.findings`、以及正文里的
   ```json {"findings": [...]}``` 块，三条路都认（外部 Agent 不一定听话）；
3. **诚实**：高危/严重如果拿不出原始请求/响应，就标 `unverified`，
   报告里必须与「已复现」区分开 —— 不能把「疑似」写成「已验证」。
"""
from __future__ import annotations

import json
import re

from . import templates

SEVERITIES = ("critical", "high", "medium", "low", "info")
# 严重度排序：越小越严重（报告/看板排序用）
RANK = {name: idx for idx, name in enumerate(SEVERITIES)}

_CONFIDENCE = {"confirmed", "suspected", "unverified"}
_MAX_ITEMS = 200
_JSON_BLOCK = re.compile(r"```(?:json|JSON)?\s*(.+?)```", re.DOTALL)
# 只有「正文里明确写了是 findings」的 JSON 才认，避免误吃其它结构化产物
_FINDINGS_KEYS = ("findings", "vulnerabilities", "issues")
# 契约模板里的占位符：Agent 把示例块原样抄回来时，不能被当成真实发现。
_PLACEHOLDER_TITLES = {"简短标题", "标题", "title", "...", "示例"}
_PLACEHOLDER_SEVERITIES = {"critical|high|medium|low|info"}


def _clip(value, limit: int = 2000) -> str:
    text = str(value or "").strip()
    return text if len(text) <= limit else text[:limit] + "…"


def normalize(items) -> list[dict]:
    """把任意形状的 findings 归一成 list[dict]；无法识别的条目丢掉。

    外部 Agent 完全可能给成 {"sql_injection": {...}} 或一段字符串 ——
    归一化在这一层做掉，下游（报告/去重/冲突检测）只面对一种形状。
    """
    if isinstance(items, dict):
        # {"sql_injection": {...}} 这种「按名字分组」的形状
        flat: list[dict] = []
        for key, value in items.items():
            if isinstance(value, dict):
                flat.append({"title": value.get("title") or key, **value})
            elif isinstance(value, str):
                flat.append({"title": str(key), "detail": value})
        items = flat
    if not isinstance(items, list):
        return []
    out: list[dict] = []
    for item in items:
        if isinstance(item, str):
            text = item.strip()
            if text:
                out.append({"title": _clip(text, 200), "severity": "info", "detail": text})
            continue
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or item.get("name") or item.get("id") or "").strip()
        if not title or title in _PLACEHOLDER_TITLES:
            continue
        raw_sev = str(item.get("severity") or item.get("level") or item.get("risk") or "").strip()
        if raw_sev.lower() in _PLACEHOLDER_SEVERITIES or "|" in raw_sev:
            continue
        severity = templates.normalize_severity(raw_sev) if raw_sev else "info"
        if severity not in SEVERITIES:
            severity = "info"
        confidence = str(item.get("confidence") or item.get("status") or "").strip().lower()
        if confidence not in _CONFIDENCE:
            confidence = "suspected"
        evidence = item.get("evidence")
        if isinstance(evidence, str):
            evidence = [{"raw": _clip(evidence)}] if evidence.strip() else []
        elif isinstance(evidence, dict):
            evidence = [{str(k): _clip(v) for k, v in evidence.items() if str(v or "").strip()}] \
                if evidence else []
        elif isinstance(evidence, list):
            evidence = [e for e in evidence if isinstance(e, (dict, str)) and e][:10]
        else:
            evidence = []
        out.append({
            "title": _clip(title, 200),
            "severity": severity,
            "severity_raw": _clip(raw_sev, 40) or severity,
            "confidence": confidence,
            "target": _clip(item.get("target") or item.get("host") or "", 300),
            "location": _clip(item.get("location") or item.get("url") or item.get("path") or "", 300),
            "detail": _clip(item.get("detail") or item.get("description") or "", 2000),
            "repro": _clip(item.get("repro") or item.get("poc") or "", 1500),
            "cvss": _clip(item.get("cvss") or "", 20),
            "evidence": evidence,
            "evidence_refs": item.get("evidence_refs") if isinstance(item.get("evidence_refs"), list) else [],
        })
        if len(out) >= _MAX_ITEMS:
            break
    return out


def from_text(text: str) -> list[dict]:
    """从正文里的 ```json 块抽 findings（服务端兜底：桥没解析时也能救回来）。"""
    body = str(text or "")
    if not body.strip():
        return []
    candidates: list = []
    blocks = _JSON_BLOCK.findall(body)
    if not blocks:
        # 没有围栏时，退一步找「最后一个平衡的大括号块」
        start, end = body.find("{"), body.rfind("}")
        if 0 <= start < end:
            blocks = [body[start:end + 1]]
    for block in blocks:
        raw = block.strip()
        if not raw or not any(k in raw for k in _FINDINGS_KEYS):
            continue
        try:
            candidates.append(json.loads(raw))
        except ValueError:
            continue
    if not candidates:
        return []
    picked = candidates[-1]
    if isinstance(picked, dict):
        for key in _FINDINGS_KEYS:
            if isinstance(picked.get(key), list):
                return normalize(picked[key])
        return normalize(picked)
    return normalize(picked)


def from_result(result: dict) -> list[dict]:
    """从一次执行回报里取 findings：显式字段优先，其次 data，最后正文兜底。"""
    if not isinstance(result, dict):
        return []
    explicit = result.get("findings")
    if isinstance(explicit, list) and explicit:
        return normalize(explicit)
    data = result.get("data")
    if isinstance(data, dict) and isinstance(data.get("findings"), list) and data["findings"]:
        return normalize(data["findings"])
    return from_text(str(result.get("output") or ""))


# evidence 里只描述「平台引用」的元数据键：不算原始请求/响应证据。
_EVIDENCE_META_KEYS = frozenset({
    "source_task_ids", "task_id", "task_ids", "agent_ids", "agent_id",
    "title", "task_title", "capability", "source", "sources",
})


def has_evidence(item: dict) -> bool:
    """这条 finding 有没有「原始请求/响应」级别的证据（不只是平台引用）。"""
    if not isinstance(item, dict):
        return False
    for key in ("evidence_detail", "evidence"):
        evidence = item.get(key)
        if isinstance(evidence, str) and evidence.strip():
            return True
        if isinstance(evidence, dict):
            # evidence 里常常混着平台元数据（source_task_ids / agent_ids / title…）：
            # 它们只说明「这条结论是谁在哪条任务上得到的」，不是原始证据。
            # 以前只要有任意非空值就算「有证据」，于是 unverified() 永远返回空 ——
            # 复核队列整条链路都被这几把元数据键堵死了。
            for k, v in evidence.items():
                if str(k) in _EVIDENCE_META_KEYS:
                    continue
                if isinstance(v, str) and v.strip():
                    return True
                if isinstance(v, (list, dict)) and v:
                    return True
                if v not in (None, "", False, 0):
                    return True
        if isinstance(evidence, list):
            for entry in evidence:
                if isinstance(entry, str) and entry.strip():
                    return True
                if isinstance(entry, dict):
                    # 平台引用只有 task_id/title/capability，不算原始证据
                    if any(k in entry for k in ("request", "response", "raw", "poc", "command")):
                        return True
    return bool(item.get("repro") and item.get("location"))


def dedupe(items: list[dict]) -> list[dict]:
    """按 (标题, 位置) 去重，保留先出现的那条，合并证据。"""
    seen: dict[tuple, dict] = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        key = (str(item.get("title") or "").strip().lower(),
               str(item.get("location") or item.get("target") or "").strip().lower())
        if key in seen:
            first = seen[key]
            # 后到的证据补进来（同一结论被两路验证时，证据越多越好）
            if not first.get("evidence") and item.get("evidence"):
                first["evidence"] = item["evidence"]
            if first.get("confidence") == "suspected" and item.get("confidence") == "confirmed":
                first["confidence"] = "confirmed"
            continue
        seen[key] = dict(item)
    return list(seen.values())


def sort_key(item: dict) -> int:
    return RANK.get(str(item.get("severity") or "info"), len(SEVERITIES))


def summarize(items: list[dict]) -> dict:
    """按严重度统计（报告/看板共用一份口径）。"""
    counts = {name: 0 for name in SEVERITIES}
    for item in items or []:
        sev = str(item.get("severity") or "info")
        counts[sev if sev in counts else "info"] += 1
    counts["total"] = sum(counts[name] for name in SEVERITIES)
    return counts
