"""探索图（Exploration Graph）：资产级的测试覆盖账本。
ARTEX 用两张图回答两个不同的问题：
- 资产图（assets.py）：目标长什么样 —— 域名/子域/IP/端口/接口的关系；
- **探索图（本模块）**：每个资产被测到什么程度 —— 哪路任务碰过它、
  从什么事实出发、试了什么、得出了什么结论。

只有资产图时，「下个项目接着上次打」只知道有什么；有了探索图才知道
**哪里还没测透** —— 这是目标驱动循环（loop）的地基：第二轮规划时把
未覆盖资产摆给主 Agent，它才能沿线索往下查，而不是每轮都拆标准八股。

状态判定（优先级从高到低）
------------
- ``vulnerable``  有 confirmed 级发现挂在该资产上
- ``suspected``   只有 suspected / 待核实发现
- ``tested``      被某个已完成任务碰过（tasks.meta.asset_ids），但没有发现
- ``discovered``  只是被探测到，没有任何任务真正测过 —— 循环要追的就是它
"""
from __future__ import annotations

from urllib.parse import urlparse

from . import assets, db

# 「没测透」有意义的资产类型：根域名/IP 是基础设施，几乎永远停在 discovered，
# 不计入覆盖缺口，否则循环永远停不下来。
ACTIONABLE_KINDS = (assets.KIND_ENDPOINT, assets.KIND_SERVICE, assets.KIND_SUBDOMAIN)

_STATUS_ORDER = {"vulnerable": 0, "suspected": 1, "tested": 2, "discovered": 3}
_EMPTY_SUMMARY = {k: 0 for k in ("total", "vulnerable", "suspected", "tested", "discovered")}


def ledger(project_id: str) -> dict:
    """项目资产的覆盖账本。资产库为空时返回空账（不抛异常）。"""
    items = assets.list_assets(project_id=project_id, limit=500)
    if not items:
        return {"assets": [], "summary": dict(_EMPTY_SUMMARY)}

    # 谁碰过：已完成任务的 meta.asset_ids（engine._settle / backfill 写入）
    touched: dict[str, list[str]] = {}
    for t in db.q(
        "SELECT id, title, meta FROM tasks WHERE project_id=? AND status='Completed'",
        (project_id,),
    ):
        meta = db.jloads(t.get("meta"), {}) or {}
        for aid in meta.get("asset_ids") or []:
            touched.setdefault(str(aid), []).append(str(t.get("title") or ""))

    # 发现挂在哪个资产上：与 assets.extract 同一套解析口径
    from .master import reporter  # 延迟导入避免环

    findings = reporter.collect_findings(project_id)
    by_value = {str(a["value"]).strip().lower(): a["id"] for a in items}
    host_ids = {
        str(a["value"]).strip().lower(): a["id"]
        for a in items
        if a["kind"] in (assets.KIND_SUBDOMAIN, assets.KIND_ROOT_DOMAIN, assets.KIND_IP)
    }
    default_host = assets._project_host(project_id)
    asset_findings: dict[str, list[dict]] = {}
    for f in findings:
        aid = _match_asset(f, by_value, host_ids, default_host)
        if aid:
            asset_findings.setdefault(aid, []).append({
                "title": str(f.get("title") or "")[:120],
                "severity": str(f.get("severity") or "info"),
                "confidence": str(f.get("confidence") or "suspected"),
            })

    out: list[dict] = []
    counts = dict(_EMPTY_SUMMARY)
    counts["total"] = len(items)
    for a in items:
        aid = a["id"]
        fs = asset_findings.get(aid) or []
        testers = touched.get(aid) or []
        if any(f["confidence"] == "confirmed" for f in fs):
            status = "vulnerable"
        elif fs:
            status = "suspected"
        elif testers:
            status = "tested"
        else:
            status = "discovered"
        counts[status] += 1
        out.append({
            "id": aid,
            "kind": a["kind"],
            "value": a["value"],
            "status": status,
            "findings": fs,
            "tested_by": testers,
        })
    out.sort(key=lambda x: (_STATUS_ORDER.get(x["status"], 9), x["kind"], x["value"]))
    return {"assets": out, "summary": counts}


def untested_assets(project_id: str, limit: int = 20) -> list[dict]:
    """「还没测透」的可行动资产（endpoint / service / subdomain）。"""
    led = ledger(project_id)
    return [a for a in led["assets"] if a["status"] == "discovered" and a["kind"] in ACTIONABLE_KINDS][:limit]


def next_round_decision(project_id: str, ok: int, failed: int) -> dict | None:
    """项目收尾时的循环裁决。返回 None = 正常收尾；dict = 发起下一轮。

    三个门槛（任何一个不满足都直接收尾）：
    1. 至少有一单成功（全败没有可续的线索）；
    2. 轮次未达上限（loop.max_rounds，默认 2）；
    3. 存在未覆盖的可行动资产（loop.min_untested，默认 1）。
    """
    if failed and not ok:
        return None
    if not db.setting_bool("loop.auto_continue", True):
        return None
    try:
        max_rounds = max(1, int(db.get_setting("loop.max_rounds", "2") or 2))
    except (TypeError, ValueError):
        max_rounds = 2
    try:
        current = max(1, int(db.get_setting(f"loop.round:{project_id}", "1") or 1))
    except (TypeError, ValueError):
        current = 1
    if current >= max_rounds:
        return None
    try:
        min_untested = max(1, int(db.get_setting("loop.min_untested", "1") or 1))
    except (TypeError, ValueError):
        min_untested = 1
    untested = untested_assets(project_id)
    if len(untested) < min_untested:
        return None
    return {
        "round": current + 1,
        "untested": untested,
        "summary": ledger(project_id)["summary"],
        "current_round": current,
    }


def _match_asset(finding: dict, by_value: dict, host_ids: dict, default_host: str) -> str:
    """把 finding 的 target/location 解析成资产 id；对不上返回空。

    与 assets.extract_from_result 的 findings 分支同一套解析：
    URL 优先，其次剥掉标注后的纯路径挂到项目主主机下。
    """
    loc = assets._PAREN_NOTE.sub("", str(finding.get("location") or "")).strip()
    tgt = assets._PAREN_NOTE.sub("", str(finding.get("target") or "")).strip()
    url = ""
    for cand in (tgt, loc):
        if "://" in cand:
            url = cand
            break
    host = assets._host_of(url) if url else ""
    path = urlparse(url).path or "" if url else ""
    if not path:
        path = assets._path_of_location(loc)
    if host:
        if path and by_value.get(f"{host}{path}"):
            return by_value[f"{host}{path}"]
        if by_value.get(host):
            return by_value[host]
        return host_ids.get(host, "")
    if path and default_host:
        return by_value.get(f"{default_host}{path}", "")
    return ""
