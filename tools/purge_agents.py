#!/usr/bin/env python3
"""清理 Agent 池：只留你真正在用的那几个。

为什么要这个工具
----------------
平台允许随时注册 Agent，于是很容易积一堆「注册过但早就不用了」的卡片：
端到端验证时起的 echo 桥、试过的 http 适配器、老版本的内置执行器……
它们占着界面，还可能在路由时被选中，让人搞不清到底是谁在干活。

用法
----
    python tools/purge_agents.py                  # 预演：只列出会删谁（不写库）
    python tools/purge_agents.py --apply          # 真的删
    python tools/purge_agents.py --apply --keep "我的主控,备用执行器"
    python tools/purge_agents.py --apply --all    # 全清（连保留名单也不留）

默认保留名单是 **dsh（DeepSeek Harness）** 和 **workbuddy（WorkBuddy CLI）** ——
这两个是真正在用的外部 Agent，其余一律视为残留。

安全约束
--------
- 默认 **dry-run**，不写库。想删必须显式 `--apply`。
- 有在飞任务（Assigned/Running/Retrying）的 Agent **拒绝删除**，
  并告诉你是哪几个任务 —— 否则那些任务会永远等一个不会回来的 Agent。
- 主 Agent 被删时会一并摘掉主身份，并在结束时提示「现在没有主 Agent」。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import db, registry, workers  # noqa: E402

# 默认保留：真正在用的两个外部 Agent
DEFAULT_KEEP = ["DeepSeek Harness", "WorkBuddy CLI"]

# 这两个桥对应的 Worker 记录。预建出来，桥一启动就按名字复用（见 bridge_agent.load_worker），
# 不会重复注册出第二张卡。状态是 offline，等桥的心跳把它拉上线 ——
# 这是「还没启动」的真实状态，不是假的占位数据。
SEED = [
    {"name": "DeepSeek Harness", "endpoint": "cli://dsh",
     "strengths": "命令行工具链、真实 TCP 扫描与漏洞验证、长任务稳定"},
    {"name": "WorkBuddy CLI", "endpoint": "cli://codebuddy",
     "strengths": "结果复核与对照分析、交叉验证结论"},
]

INFLIGHT = ("Assigned", "Running", "Retrying")


def _inflight_titles(agent_id: str) -> list[str]:
    marks = ",".join("?" for _ in INFLIGHT)
    rows = db.q(
        f"SELECT title FROM tasks WHERE agent_id=? AND status IN ({marks})",
        (agent_id, *INFLIGHT),
    )
    return [str(r["title"]) for r in rows]


def main() -> int:
    ap = argparse.ArgumentParser(description="清理 Agent 池")
    ap.add_argument("--apply", action="store_true", help="真的删；不加就是只列出")
    ap.add_argument("--keep", default=",".join(DEFAULT_KEEP),
                    help="要保留的 Agent 名称，逗号分隔")
    ap.add_argument("--all", action="store_true", help="全部清掉（忽略 --keep）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--seed", action="store_true",
                    help="清理后补建 dsh / workbuddy 两条 Worker 记录（桥启动时按名字复用）")
    args = ap.parse_args()

    db.init_db()
    keep = set() if args.all else {n.strip() for n in args.keep.split(",") if n.strip()}

    agents = registry.list_agents()
    if not agents:
        print("Agent 池本来就是空的。")
        return 0

    to_keep: list[dict] = []
    to_delete: list[dict] = []
    blocked: list[tuple[dict, list[str]]] = []

    for agent in agents:
        if agent["name"] in keep:
            to_keep.append(agent)
            continue
        inflight = _inflight_titles(agent["id"])
        if inflight:
            blocked.append((agent, inflight))
            continue
        to_delete.append(agent)

    master = registry.get_master()
    removing_master = bool(master and any(a["id"] == master["id"] for a in to_delete))

    if args.json:
        print(json.dumps({
            "keep": [a["name"] for a in to_keep],
            "delete": [a["name"] for a in to_delete],
            "blocked": [{"name": a["name"], "tasks": t} for a, t in blocked],
            "master_removed": removing_master,
        }, ensure_ascii=False, indent=2))
    else:
        print("=" * 58)
        print(" Agent 池清理" + ("" if args.apply else "（预演，不写库）"))
        print("=" * 58)
        if to_keep:
            print(f"保留（{len(to_keep)}）：")
            for a in to_keep:
                tag = " [主 Agent]" if master and a["id"] == master["id"] else ""
                print(f"  ✓ {a['name']}{tag}")
        if to_delete:
            print(f"删除（{len(to_delete)}）：")
            for a in to_delete:
                kind = a.get("kind") or "-"
                print(f"  × {a['name']}  ({kind})")
        if blocked:
            print(f"跳过（{len(blocked)}）—— 还有在飞任务，删了它们会永远等：")
            for a, tasks in blocked:
                print(f"  ! {a['name']}：{'、'.join(tasks[:3])}")
        if not to_delete:
            print("没有需要删除的。")

    if not args.apply:
        if to_delete:
            print("-" * 58)
            print("确认无误后加 --apply 真正执行。")
        return 0

    # ---- 执行 ----
    removed: list[str] = []
    for agent in to_delete:
        if (agent.get("kind") or "").lower() == "remote":
            ok = workers.remove(agent["id"])
        else:
            ok, _reason = registry.unregister_agent(agent["id"])
        if ok:
            removed.append(agent["name"])

    if not args.json:
        print("-" * 58)
        print(f"已删除 {len(removed)} 个 Agent。")

    # ---- 可选：补建两个真实要用的 Worker 记录 ----
    if args.seed:
        existing = {a["name"] for a in registry.list_agents()}
        for spec in SEED:
            if spec["name"] in existing:
                continue
            created = workers.register(
                name=spec["name"],
                endpoint=spec["endpoint"],
                max_concurrency=1,
                strengths=spec["strengths"],
            )
            # 刚建出来还没心跳，先标离线：显示「在线」但其实没桥，反而更误导
            db.x("UPDATE workers SET status='offline' WHERE id=?", (created["id"],))
            registry.update_agent(created["id"], status="offline")
            if not args.json:
                print(f"已补建：{spec['name']}（{spec['endpoint']}）—— 启动对应桥后自动上线")

    if not args.json:
        now_master = registry.get_master()
        if now_master:
            print(f"当前主 Agent：{now_master['name']}")
        else:
            print("当前没有主 Agent —— 汇总类任务会无处可派，请到 Agent 池指定一个。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
