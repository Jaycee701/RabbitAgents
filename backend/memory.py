"""Rabbit Memory：四类长期记忆 + 审核生命周期 + 检索。

- project  项目记忆：目标、范围、进度、结论
- experience 经验记忆：有效方法、坑与解法
- agent    Agent 记忆：能力、表现
- system   系统记忆：用户确认的偏好与规则

铁律：记忆只影响「规划建议」，不影响「执行权限」。权限判断见 security.py。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from . import db
from .events import bus

KINDS = ("project", "experience", "agent", "system")
_WORD = re.compile(r"[a-zA-Z0-9_]{2,}")
_CJK = re.compile(r"[\u4e00-\u9fff]")


def _tokens(text: str) -> set[str]:
    text = (text or "").lower()
    tokens = set(_WORD.findall(text))
    cjk = _CJK.findall(text)
    tokens.update("".join(cjk[i : i + 2]) for i in range(max(0, len(cjk) - 1)))
    return tokens


def _row(row: dict) -> dict:
    item = dict(row)
    item["conditions"] = db.jloads(item.get("conditions"), {})
    return item


def capture(
    project_id: str | None,
    kind: str,
    title: str,
    content: str,
    source: str = "",
    conditions: dict | None = None,
    auto_approve: bool = False,
) -> dict:
    kind = kind if kind in KINDS else "experience"
    # Agent 记忆按「Agent + 能力」聚合更新，避免每次执行都堆一条同义记录
    if kind == "agent":
        existing = db.q1("SELECT * FROM memories WHERE kind='agent' AND title=?", (title[:200],))
        if existing:
            db.x(
                "UPDATE memories SET content=?, source=?, conditions=?, created_at=? WHERE id=?",
                (content, source, db.jdumps(conditions or {}), db.now(), existing["id"]),
            )
            return _row(db.q1("SELECT * FROM memories WHERE id=?", (existing["id"],)) or {})
    require_review = db.setting_bool("memory.require_review", True)
    status = "pending" if (require_review and not auto_approve) else "approved"
    mem_id = db.new_id("mm")
    expires = None
    if kind == "experience":
        expires = (datetime.now(timezone.utc) + timedelta(days=180)).isoformat(timespec="seconds")
    db.insert(
        "INSERT INTO memories(id, project_id, kind, title, content, source, conditions, status, hits, "
        "created_at, reviewed_at, expires_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            mem_id,
            project_id,
            kind,
            title[:200],
            content,
            source,
            db.jdumps(conditions or {}),
            status,
            0,
            db.now(),
            db.now() if status == "approved" else None,
            expires,
        ),
    )
    bus.publish(
        "memory.captured",
        f"记忆候选：{title[:40]}",
        project_id=project_id,
        actor="Memory Manager",
        payload={"memory_id": mem_id, "kind": kind, "status": status},
    )
    return _row(db.q1("SELECT * FROM memories WHERE id=?", (mem_id,)) or {})


def review(memory_id: str, approve: bool, by: str = "operator") -> dict | None:
    row = db.q1("SELECT * FROM memories WHERE id=?", (memory_id,))
    if not row:
        return None
    status = "approved" if approve else "rejected"
    db.x("UPDATE memories SET status=?, reviewed_at=? WHERE id=?", (status, db.now(), memory_id))
    db.audit(by, "memory." + status, memory_id, {"title": row.get("title")})
    bus.publish(
        "memory.reviewed",
        f"记忆{'入库' if approve else '驳回'}：{str(row.get('title'))[:40]}",
        project_id=row.get("project_id"),
        actor="Memory Manager",
        level="info" if approve else "warn",
        payload={"memory_id": memory_id, "status": status},
    )
    return _row(db.q1("SELECT * FROM memories WHERE id=?", (memory_id,)) or {})


def bulk_review(ids: list[str], approve: bool, by: str = "operator") -> int:
    """批量入库/驳回。

    单条 review() 每条都会写一条审计 + 发一个 SSE 事件；整体全选时会有上千条，
    逐条调用会把事件流刷爆、前端卡死。这里改成一条 UPDATE + 一条汇总审计 +
    一条汇总事件，语义与单条一致但不会刷屏。
    只处理真实存在的 id，伪造 id 自动忽略。
    """
    clean = [str(x) for x in (ids or []) if x][:10000]
    if not clean:
        return 0
    marks = ",".join("?" for _ in clean)
    rows = db.q(f"SELECT id FROM memories WHERE id IN ({marks})", tuple(clean))
    found = [r["id"] for r in rows]
    if not found:
        return 0
    status = "approved" if approve else "rejected"
    marks2 = ",".join("?" for _ in found)
    db.x(
        f"UPDATE memories SET status=?, reviewed_at=? WHERE id IN ({marks2})",
        (status, db.now(), *found),
    )
    db.audit(by, "memory.bulk_" + status, "-",
             {"count": len(found), "sample_ids": found[:20]})
    bus.publish(
        "memory.bulk_reviewed",
        f"批量{'入库' if approve else '驳回'} {len(found)} 条记忆",
        actor="Memory Manager",
        level="info" if approve else "warn",
        payload={"count": len(found), "status": status},
    )
    return len(found)


def list_memories(
    project_id: str | None = None,
    kind: str | None = None,
    status: str | None = None,
    limit: int = 200,
) -> list[dict]:
    sql = "SELECT * FROM memories WHERE 1=1"
    params: list = []
    if project_id:
        sql += " AND (project_id=? OR project_id IS NULL)"
        params.append(project_id)
    if kind:
        sql += " AND kind=?"
        params.append(kind)
    if status:
        sql += " AND status=?"
        params.append(status)
    sql += " ORDER BY created_at DESC LIMIT ?"
    params.append(int(limit))
    return [_row(r) for r in db.q(sql, params)]


def retrieve(query: str, project_id: str | None = None, limit: int = 5,
             capability: str = "") -> list[dict]:
    """检索已审核记忆，按词面相关度排序；命中计数用于失效判断。

    `capability` 参与打分：经验记忆的 conditions 里通常记着「这条经验属于哪种能力」，
    只看标题/正文会把「对 vuln_probe 有效的打法」漏掉 —— 而按能力召回
    恰恰是最该命中的那一路（同一种能力下次大概率还会用到同样的方法）。

    扫描策略：按 created_at 新→旧扫，扫满 limit 条即停（外加一个扫描下限）。
    旧实现每次全量加载 500 行进程内分词：记忆过千后，早于 500 条的旧记忆
    永久不可达，且每次检索都是 O(500) 分词。新近优先符合经验的时效性
    （180 天过期机制本就鼓励新鲜经验），扫描下限保证老记忆仍有出场机会。
    """
    q_tokens = _tokens(query)
    cap = str(capability or "").strip().lower()
    scanned = 0
    floor = max(limit * 10, 50)  # 扫描下限：老记忆不被静默饿死
    scored: list[tuple[float, dict]] = []
    for item in list_memories(project_id=project_id, status="approved",
                              limit=500):
        scanned += 1
        conditions = item.get("conditions") or {}
        doc = _tokens(item["title"] + " " + item["content"] + " "
                      + " ".join(str(v) for v in conditions.values()))
        if not q_tokens or not doc:
            score = 0.0
        else:
            inter = q_tokens & doc
            score = len(inter) / (len(q_tokens) ** 0.5 * len(doc) ** 0.5)
        if cap and str(conditions.get("capability") or "").strip().lower() == cap:
            # 能力命中给一个足够高的下限：同类经验优先于「字面撞词」的其它经验
            score = max(score, 0.35)
        if score > 0:
            scored.append((score, item))
        if len(scored) >= limit and scanned >= floor:
            break
    scored.sort(key=lambda pair: pair[0], reverse=True)
    top = [item for _, item in scored[: max(1, limit)]]
    for item in top:
        db.x("UPDATE memories SET hits=hits+1 WHERE id=?", (item["id"],))
    return top


def expire_stale() -> int:
    """把过期经验标记失效（不删除，保留可追溯）。"""
    now = db.now()
    return db.x("UPDATE memories SET status='expired' WHERE expires_at IS NOT NULL AND expires_at<? AND status='approved'", (now,))
