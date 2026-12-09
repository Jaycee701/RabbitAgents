"""漏洞台账：把散落在任务 output_data / 报告 Markdown 里的发现落成结构化数据。

为什么单独一个模块
==================
`findings.py` 定义了发现的形状（title/severity/confidence/evidence），
但发现本身一直只活在任务的 output_data 和报告正文里——`collect_findings()`
每次都现扫全部任务，再按标题归并。后果：

- 没有稳定 ID，跨轮次没法跟踪「上轮那 5 个高危这轮修了几个」；
- 状态（待验证 / 已复现 / 误报 / 已修复）无处存；
- `exploration.py` 判断资产是 vulnerable 还是 tested 只能靠临时归并，
  证据链断了它就判不准；
- Payload 经验库无从筛选「真的复现过」的攻击载荷。

本模块做三件事：
1. `record()` —— 任务结算时把归一化发现写入 findings 表（幂等，按 task+dedup_key）；
2. `collect()` —— 从表里读台账，供报告/看板/探索图共用；
3. `status transition` —— 状态流转（open → verified / false_positive / fixed）。

去重口径沿用 `reporter._title_merge_key`（去空白标点），避免两处算法不一致。
"""
from __future__ import annotations

import re
from typing import Any

from . import db, findings as findings_mod


def dedup_key(title: Any) -> str:
    """标题归一化：去标点 + 去来源标注（「（复核新增）」这类后缀）。

    reporter._title_merge_key 只去符号，括号里的中文来源词会留下，于是
    「越权访问 /api/user?id=1」和「…（复核新增）」被当成两条不同发现。
    这里把常见来源后缀先剥掉，再走同一套符号归一化。
    """
    text = str(title or "")
    for marker in ("复核新增", "复核补充", "补充验证", "二次验证", "回归复测"):
        text = text.replace(marker, "")
    return re.sub(r"[\W_]+", "", text, flags=re.UNICODE).lower()


def _target_of(item: dict) -> tuple[str, str]:
    """从发现的各处字段里拆出目标与端点，存成两列便于按资产聚合。"""
    target = str(item.get("target") or item.get("host") or item.get("domain") or "")
    endpoint = str(
        item.get("endpoint") or item.get("url") or item.get("path") or item.get("location") or ""
    )
    if not endpoint and target.startswith(("http://", "https://")):
        target, endpoint = "", target
    return target[:500], endpoint[:1000]


def record(project_id: str, task_id: str, items: list[dict],
           execution_id: str = "", agent_id: str = "") -> int:
    """把一批归一化发现落库。返回实际写入条数（含更新）。

    幂等键 = (project_id, dedup_key) —— **项目级**，不含 task_id。

    早先是 (project_id, task_id, dedup_key)，只防「同一任务重跑」，完全不管
    跨任务：5 路并行各扫到「公告系统匿名可读」，就入 5 条台账，报告里写成
    5 条 high。用户实测 99 条发现里真实独立问题约 7 类，剩下的全是同问题
    在不同任务里复述（2026-12-02 按用户反馈修正）。

    现在同项目同 dedup_key 一律更新：证据取并集，severity 取高、confidence
    只升不降，并把所有发现过它的 task_id 累积进 evidence.source_task_ids，
    保住「谁发现的」这条溯源线索。
    """
    if not project_id or not task_id or not items:
        return 0
    now = db.now()
    written = 0
    for raw in items:
        item = findings_mod.normalize([raw])
        if not item:
            continue
        f = item[0]
        key = dedup_key(f.get("title"))
        if not key:
            continue
        target, endpoint = _target_of(f)
        old = db.q1(
            "SELECT * FROM findings WHERE project_id=? AND dedup_key=?",
            (project_id, key),
        )
        evidence = f.get("evidence") or {}
        if old:
            merged = db.jloads(old.get("evidence"), {}) or {}
            if not isinstance(merged, dict):
                merged = {"raw": merged}
            if isinstance(evidence, dict):
                merged.update(evidence)
            elif isinstance(evidence, list) and evidence:
                raw_list = list(merged.get("raw") or []) if isinstance(merged.get("raw"), list) else []
                for ev_item in evidence:
                    if ev_item not in raw_list:
                        raw_list.append(ev_item)
                merged["raw"] = raw_list
            # 累积所有发现过它的任务：项目级去重后 task_id 列只留最早那个，
            # 别的来源只能靠这里保住，否则「谁还发现过」就断了。
            src = set(merged.get("source_task_ids") or [])
            if task_id:
                src.add(task_id)
            merged["source_task_ids"] = sorted(src)
            # 参与过的 Agent 另记一份：验证者/复现者也要留痕，但绝不能覆盖
            # ``findings.agent_id``（那是「谁最早发现的」，交叉验证红线要用它）。
            agents = set(str(a) for a in (merged.get("agent_ids") or []) if str(a or ""))
            if old.get("agent_id"):
                agents.add(str(old["agent_id"]))
            if agent_id:
                agents.add(str(agent_id))
            if agents:
                merged["agent_ids"] = sorted(agents)
            # 严重度取更高、置信度只升不降、状态不回退
            severity = f.get("severity") or old["severity"]
            if findings_mod.RANK.get(severity, 9) > findings_mod.RANK.get(old["severity"], 9):
                severity = old["severity"]
            confidence = "confirmed" if (
                f.get("confidence") == "confirmed" or old["confidence"] == "confirmed"
            ) else (f.get("confidence") or old["confidence"])
            db.x(
                "UPDATE findings SET severity=?, confidence=?, detail=?, target=?, endpoint=?, "
                "evidence=?, execution_id=?, agent_id=?, updated_at=? WHERE id=?",
                (severity, confidence, str(f.get("detail") or old["detail"])[:8000],
                 target or old["target"], endpoint or old["endpoint"],
                 db.jdumps(merged), execution_id or old["execution_id"],
                 # 发现者只认最早那位：后续任务（尤其是复核任务）再报同一条时
                 # 不能把 agent_id 改掉 —— 否则 verify.mark_verdict 会误判
                 # 「验证者 = 发现者」而拒绝裁决，自动复核闭环永远走不完。
                 old["agent_id"] or agent_id, now, old["id"]),
            )
            written += 1
            continue
        # 首次入库也要记下来源任务，否则后续合并时不知道「最早是谁发现的」
        first_ev = dict(evidence) if isinstance(evidence, dict) else {"raw": evidence}
        first_ev["source_task_ids"] = [task_id] if task_id else []
        db.insert(
            "INSERT INTO findings(id,project_id,task_id,execution_id,agent_id,dedup_key,"
            "title,severity,confidence,detail,target,endpoint,evidence,source,status,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (db.new_id("fd"), project_id, task_id, execution_id, agent_id, key,
             str(f.get("title") or "")[:500], f.get("severity") or "info",
             f.get("confidence") or "suspected", str(f.get("detail") or "")[:8000],
             target, endpoint, db.jdumps(first_ev), f.get("source") or "", "open", now, now),
        )
        written += 1
    return written


def collect(project_id: str, include_closed: bool = False) -> list[dict]:
    """读台账。默认返回未关闭的（open/verifying/verified），误报与已修复不进报告。"""
    rows = db.q(
        "SELECT * FROM findings WHERE project_id=?" + ("" if include_closed else
         " AND status IN ('open','verifying','verified')") + " ORDER BY created_at",
        (project_id,),
    )
    out: list[dict] = []
    merged: dict[str, dict] = {}
    for r in rows:
        item = dict(r)
        item["evidence"] = db.jloads(item.get("evidence"), {}) or {}
        # 同一问题可能被多个任务报过：按 dedup_key 归并，与 reporter 口径一致
        key = item.get("dedup_key") or dedup_key(item.get("title"))
        if key not in merged:
            merged[key] = item
        else:
            old = merged[key]
            if findings_mod.RANK.get(item["severity"], 9) < findings_mod.RANK.get(old["severity"], 9):
                old["severity"] = item["severity"]
            if item["confidence"] == "confirmed":
                old["confidence"] = "confirmed"
            ev = old.get("evidence") or {}
            incoming = item.get("evidence") or {}
            # evidence 形状不统一：老数据可能是 list，新约定是 dict。
            # 两种都能并，别因为一条 list 把整个台账读崩。
            if isinstance(ev, dict) and isinstance(incoming, dict):
                ev.update(incoming)
            elif isinstance(ev, list) and isinstance(incoming, list):
                ev = ev + [x for x in incoming if x not in ev]
            elif isinstance(ev, list) and isinstance(incoming, dict):
                ev = ev + [incoming]
            elif isinstance(ev, dict) and isinstance(incoming, list):
                ev = {**ev, "items": incoming}
            old["evidence"] = ev
            old["task"] = f"{old.get('task_id','')}、{item.get('task_id','')}"
    return sorted(merged.values(), key=lambda x: findings_mod.RANK.get(x.get("severity"), 9))


def set_status(finding_id: str, status: str, note: str = "", by: str = "") -> bool:
    """发现状态流转 —— 统一委托给 verify 模块，避免两套状态机各说各话。

    早先这里是「任意跳转」：已驳回的能被改成 verified，且不记录谁验的。
    2026-12-02 起走 verify.mark_verdict：状态机校验 + 交叉验证 + 裁决留痕。
    保留本函数是因为 /api/findings/{id}/status 已经挂在上面，不破坏调用方。
    """
    from . import verify as verify_mod

    row = db.q1("SELECT id FROM findings WHERE id=?", (finding_id,))
    if not row:
        return False
    st = verify_mod._ALIAS.get(status, status)
    if st == "open":
        verify_mod.reset(finding_id)
        return True
    if st == "verifying":
        verify_mod.attach_task(finding_id, "", by)
        return True
    # verified / rejected / fixed 都走裁决
    try:
        verify_mod.mark_verdict(finding_id, st, by=by, note=note)
    except ValueError:
        # fixed 不是裁决值，直接改状态（复现成功后修好）
        if st != "fixed":
            raise
        db.x("UPDATE findings SET status='fixed', updated_at=? WHERE id=?", (db.now(), finding_id))
    return True


def unverified(project_id: str) -> list[dict]:
    """高危/严重但没有原始请求响应证据的发现 —— 报告归档前给出去补测。"""
    out = []
    for f in collect(project_id):
        if f.get("severity") in ("critical", "high") and not findings_mod.has_evidence(
            {"evidence": f.get("evidence") or {}}
        ):
            out.append(f)
    return out
