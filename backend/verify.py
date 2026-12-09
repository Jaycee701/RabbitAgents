"""发现验证闭环：把「agent 自报」升级为「他人复现」。

为什么要有这一层
----------------
`findings.confidence` 是**发现者自己填的**。一个 agent 说 "confirmed"，
不代表任何人复现过 —— 用户实测 92 条发现全是 open、零 verified，
"闭环都没做好"的批评就来自这里。

现在补上机器可执行的闭环：
    open ──派验证任务──▶ verifying ──裁决──▶ verified / rejected
      └────────────── 人工直接裁决 ──────────────┘

规则
----
- 交叉验证：验证任务必须派给**发现者以外**的 agent，自己证自己不算数。
- 只验证值得验证的：high/critical 一律进验证队列；medium 看是否有证据；
  low/info 不占用验证预算（否则 92 条全排队，永远跑不完）。
- 裁决只升不降：已 verified 的不会被后续 rejected 覆盖，反之亦然；
  想翻案得显式重置（`reset`）。
"""
from __future__ import annotations

from typing import Any

from . import db

# 状态机：非法迁移一律拒绝，避免「已驳回的又变回待验证」这种账实不符
_TRANSITIONS: dict[str, set[str]] = {
    "open": {"verifying", "verified", "rejected", "fixed"},
    "verifying": {"verified", "rejected", "open", "fixed"},
    "verified": {"fixed"},   # 复现成功 → 修好了；翻案用 reset
    "rejected": set(),
    "fixed": set(),
}
# 旧状态名兼容：false_positive 就是 rejected
_ALIAS = {"false_positive": "rejected", "已修复": "fixed"}

VALID_VERDICTS = ("verified", "rejected")

# 需要进验证队列的严重度：high/critical 全量，medium 仅在无证据时
_ALWAYS_VERIFY = ("high", "critical")


def _has_evidence(finding: dict) -> bool:
    """有没有可复现的原始证据（request/response/poc/command）。"""
    ev = db.jloads(finding.get("evidence"), {}) or {}
    if not isinstance(ev, dict):
        return bool(ev)
    for k in ("request", "response", "raw", "poc", "command", "payload", "curl"):
        if ev.get(k):
            return True
    return False


def needs_verification(finding: dict, dispatch_only: bool = False) -> bool:
    """这条发现该不该进验证队列 —— **全项目唯一判定口径**。

    派发侧（engine._auto_verify_findings）和展示侧（pending）都调这里，
    避免两块各写一套标准、结果发现漏网（2026-12-02 收敛）。

    判定看**证据**而不是 confidence：
      - high/critical + 有证据 + 自报 confirmed → 不派。证据本身可复核，
        人看一眼报文就能判断，再派一条任务只是重复劳动；
      - high/critical + 无证据 → 派，不管自报什么。空口 confirmed 最该验；
      - high/critical + 有证据但自报 suspected → 派，自己都不确定就别拿来交付；
      - medium 无证据 → 派；low/info 不占验证预算。
    """
    if str(finding.get("status") or "open") != "open":
        return False
    sev = str(finding.get("severity") or "info").lower()
    conf = str(finding.get("confidence") or "").lower()
    has_ev = _has_evidence(finding)
    if sev in _ALWAYS_VERIFY:
        return not (has_ev and conf == "confirmed")
    if sev == "medium":
        # 中危只在**展示侧**算「待验证」，不自动派复核任务：
        # 否则每条中危都要占一个任务位，验证任务会把正常作业挤掉。
        # 派发侧（dispatch_only=True）只处理高危/严重。
        return (not has_ev) and not dispatch_only
    return False


def pending(project_id: str, limit: int = 50) -> list[dict]:
    """待验证清单（按严重度倒序，high 先验）。"""
    if not project_id:
        return []
    rows = db.q(
        "SELECT * FROM findings WHERE project_id=? AND status IN ('open','verifying') "
        "ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
        "WHEN 'medium' THEN 2 WHEN 'low' THEN 3 ELSE 4 END, created_at DESC LIMIT ?",
        (project_id, max(1, int(limit or 50))),
    )
    out = []
    for r in rows:
        if not (needs_verification(r) or r.get("status") == "verifying"):
            continue
        item = dict(r)
        # 有证据 = 只需人工看一眼；无证据 = 得真去复现。两者工作量和
        # 责任都不同，不能都叫「待验证」混在一起（2026-12-02 区分）。
        item["has_evidence"] = _has_evidence(r)
        item["needs_reproduce"] = not item["has_evidence"]
        out.append(item)
    return out


def stats(project_id: str) -> dict:
    """验证覆盖度：多少已裁决、多少还悬着。"""
    rows = db.q(
        "SELECT status, COUNT(*) AS c FROM findings WHERE project_id=? GROUP BY status",
        (project_id,),
    )
    by_status = {str(r["status"]): int(r["c"]) for r in rows}
    total = sum(by_status.values())
    verified = by_status.get("verified", 0)
    rejected = by_status.get("rejected", 0)
    open_n = by_status.get("open", 0)
    verifying = by_status.get("verifying", 0)
    settled = verified + rejected
    # 细分未决项：需真复现 vs 证据齐全待复核
    repro = 0
    review = 0
    for r in db.q(
        "SELECT * FROM findings WHERE project_id=? AND status IN ('open','verifying')",
        (project_id,),
    ):
        if _has_evidence(r):
            review += 1
        else:
            repro += 1
    return {
        "total": total,
        "open": open_n,
        "need_reproduce": repro,
        "need_review": review,
        "verifying": verifying,
        "verified": verified,
        "rejected": rejected,
        "unsettled": open_n + verifying,
        "coverage": round(settled / total, 4) if total else 1.0,
    }


def mark_verdict(finding_id: str, verdict: str, by: str = "",
                 note: str = "", from_task: str = "", verifier_id: str = "") -> dict:
    """记录裁决并流转状态。返回更新后的发现。

    verdict: verified（复现成功）/ rejected（不成立）。
    by:      验证者 agent 名（留痕，便于追责「谁验的」）。
    """
    verdict = _ALIAS.get(verdict, verdict)
    if verdict not in VALID_VERDICTS:
        raise ValueError(f"verdict 必须是 {VALID_VERDICTS} 之一")
    row = db.q1("SELECT * FROM findings WHERE id=?", (finding_id,))
    if not row:
        raise ValueError("发现不存在")
    cur = str(row.get("status") or "open")
    if verdict not in _TRANSITIONS.get(cur, set()):
        raise ValueError(f"状态 {cur} 不能直接变成 {verdict}（先 reset 或走 verifying）")

    # 交叉验证红线：验证者不能是发现者本人
    finder_id = str(row.get("agent_id") or "")
    if finder_id and ((verifier_id and verifier_id == finder_id) or (by and by == finder_id)):
        raise ValueError("验证者不能是发现者本人（自证不算验证）")

    now = db.now()
    db.x(
        "UPDATE findings SET status=?, verdict=?, verdict_by=?, verdict_at=?, "
        "verdict_note=?, updated_at=? WHERE id=?",
        (verdict, verdict, by, now, str(note or "")[:2000], now, finding_id),
    )
    try:
        from . import events
        events.bus.publish(
            f"finding.{verdict}",
            f"发现「{str(row.get('title'))[:40]}」裁决为 {verdict}"
            + (f"（验证者 {by}）" if by else ""),
            project_id=row.get("project_id") or "",
            actor=by or "operator",
            level="info" if verdict == "verified" else "warn",
        )
    except Exception:  # noqa: BLE001 - 事件是留痕，写不进去不该让裁决失败
        pass
    return dict(db.q1("SELECT * FROM findings WHERE id=?", (finding_id,)) or {})


def reset(finding_id: str) -> dict:
    """把终态发现打回待验证（误判纠正用）。"""
    row = db.q1("SELECT * FROM findings WHERE id=?", (finding_id,))
    if not row:
        raise ValueError("发现不存在")
    db.x(
        "UPDATE findings SET status='open', verdict='', verdict_by='', verdict_at='', "
        "verdict_note='', verify_task_id='', updated_at=? WHERE id=?",
        (db.now(), finding_id),
    )
    return dict(db.q1("SELECT * FROM findings WHERE id=?", (finding_id,)) or {})


def attach_task(finding_id: str, task_id: str, verifier: str = "") -> None:
    """把验证任务挂到发现上，状态推到 verifying。"""
    row = db.q1("SELECT status FROM findings WHERE id=?", (finding_id,))
    if not row:
        return
    cur = str(row.get("status") or "open")
    if "verifying" not in _TRANSITIONS.get(cur, set()):
        return
    db.x(
        "UPDATE findings SET status='verifying', verify_task_id=?, updated_at=? WHERE id=?",
        (task_id, db.now(), finding_id),
    )


# ---------------- 超时回收 ----------------

# verifying 超过这个时长还拿不到裁决，就打回 open 重派。
# 复核任务失败/桥挂掉/agent 领了不干，都会让发现永久卡在 verifying —— 
# 这是死锁，必须有回收。24h 是「一天内该出结论」的作业节奏。
STALE_HOURS = 24


def reclaim_stale(project_id: str = "", hours: int | None = None) -> int:
    """把卡在 verifying 太久的发现打回 open，让它重新进队列。"""
    from datetime import datetime, timedelta

    hours = STALE_HOURS if hours is None else max(1, int(hours))
    sql = "SELECT id, updated_at FROM findings WHERE status='verifying'"
    params: tuple = ()
    if project_id:
        sql += " AND project_id=?"
        params = (project_id,)
    candidates = db.q(sql, params)
    rows = []
    for r in candidates:
        try:
            updated = datetime.fromisoformat(str(r.get("updated_at") or ""))
            now_dt = datetime.now(updated.tzinfo)
            if (now_dt - updated) > timedelta(hours=hours):
                rows.append(r)
        except (TypeError, ValueError):
            continue
    for r in rows:
        db.x(
            "UPDATE findings SET status='open', verify_task_id='', verdict='', "
            "verdict_note=?, updated_at=? WHERE id=? AND status='verifying'",
            (f"验证超时（{hours}h）回收，重新排队", db.now(), r["id"]),
        )
    if rows:
        try:
            from . import events
            events.bus.publish(
                "finding.verify_reclaimed",
                f"{len(rows)} 条发现的验证超时，已打回待验证队列",
                project_id=project_id or None, actor="Verifier", level="warn",
            )
        except Exception:  # noqa: BLE001
            pass
    return len(rows)


def assignable_verifier(finding: dict) -> str:
    """挑一个非发现者的在线 agent **id**，给复核任务做指定。

    必须返回 id：workers.claim 里用的是 `payload.assigned_agent == worker_id`
    （id 比较），返回名字会永远匹配不上，等于没指定。
    不指定的话任何 agent 都能领，包括发现者自己 —— 领了也白跑
    （mark_verdict 会拒绝自证），发现继续卡在 verifying。
    """
    try:
        from . import registry
    except Exception:  # noqa: BLE001
        return ""
    finder = str(finding.get("agent_id") or "")
    for a in registry.list_agents():
        if str(a.get("id") or "") == finder:
            continue
        if str(a.get("role") or "worker") == "master":
            continue
        if a.get("status") not in registry.ONLINE_STATES:
            continue
        return str(a.get("id") or "")
    return ""
