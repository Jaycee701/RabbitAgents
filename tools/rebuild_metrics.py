#!/usr/bin/env python3
"""从 executions 明细重建 agent_metrics 累计指标。

为什么需要它
------------
`agent_metrics` 是**只增累加器**：每完成一次执行就 total+1、success/failed+1
（registry.record_result）。它不保存明细，也没法回滚。

而 `executions` 是明细表。清理孤儿数据（删掉指向已删项目/任务的执行记录）时，
两者就会脱钩：metrics 还记着"这 20 次执行"，明细里一条都没有了。后果有两个：

  1. 界面显示的成功率与明细对不上，用户以为数据坏了；
  2. 更实际——`metrics.py` 拿成功率做路由排序，38% 的假数字会让一个
     健康的终端排到后面，等于用脏数据做调度决策。

所以清理完 executions 之后，必须跑一次本脚本把计数拉回明细。

用法
----
    python tools/rebuild_metrics.py          # 重建
    python tools/rebuild_metrics.py --dry-run  # 只打印将要变成什么

口径
----
    total   = executions 里该 agent 的记录数
    success = status='Succeeded' 的条数
    failed  = status IN ('Failed','Cancelled') 的条数
    avg_latency_ms = total_latency_ms / total

注意：明细被删掉的执行（历史清理）会从计数里消失。这是"以明细为准"的必然
代价 —— 宁可少记，也不能让一个无法追查的数字继续影响调度。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import db  # noqa: E402


def snapshot() -> dict[str, dict]:
    rows = db.q("SELECT * FROM agent_metrics")
    return {r["agent_id"]: dict(r) for r in rows}


def rebuild(dry_run: bool = False) -> list[dict]:
    before = snapshot()
    agents = db.q("SELECT id, name FROM agents ORDER BY name")
    report: list[dict] = []

    for a in agents:
        aid = a["id"]
        agg = db.q1(
            "SELECT COUNT(*) total, "
            "SUM(CASE WHEN status='Succeeded' THEN 1 ELSE 0 END) ok, "
            "SUM(CASE WHEN status IN ('Failed','Cancelled') THEN 1 ELSE 0 END) bad, "
            "SUM(COALESCE(latency_ms,0)) lat "
            "FROM executions WHERE agent_id=?",
            (aid,),
        ) or {}
        total = int(agg.get("total") or 0)
        ok = int(agg.get("ok") or 0)
        bad = int(agg.get("bad") or 0)
        lat = int(agg.get("lat") or 0)
        avg = int(lat / total) if total else 0

        old = before.get(aid) or {}
        item = {
            "agent": a["name"],
            "old": f"{old.get('total', 0)}/{old.get('success', 0)}/{old.get('failed', 0)}",
            "new": f"{total}/{ok}/{bad}",
            "changed": (old.get("total", 0) != total
                        or old.get("success", 0) != ok
                        or old.get("failed", 0) != bad),
        }
        report.append(item)

        if not dry_run and item["changed"]:
            db.x(
                "INSERT INTO agent_metrics(agent_id, total, success, failed, total_latency_ms, "
                "avg_latency_ms, updated_at) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(agent_id) DO UPDATE SET total=excluded.total, "
                "success=excluded.success, failed=excluded.failed, "
                "total_latency_ms=excluded.total_latency_ms, "
                "avg_latency_ms=excluded.avg_latency_ms, updated_at=excluded.updated_at",
                (aid, total, ok, bad, lat, avg, db.now()),
            )
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description="从 executions 重建 agent_metrics")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不写库")
    args = ap.parse_args()

    report = rebuild(dry_run=args.dry_run)
    print("=" * 62)
    print(f"{'Agent':22} {'原 total/ok/bad':>18} {'新 total/ok/bad':>18}")
    print("-" * 62)
    for r in report:
        flag = "  ← 变化" if r["changed"] else ""
        print(f"{r['agent'][:22]:22} {r['old']:>18} {r['new']:>18}{flag}")
    print("=" * 62)
    print("（dry-run，未写库）" if args.dry_run else "已写库")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
