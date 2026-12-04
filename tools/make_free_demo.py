"""造一个「复杂」的零成本演示项目：不调任何模型，只跑平台自带的 native 工具。

为什么需要这个
==============
主 Agent 拆解要调它的模型，API 没钱就跑不动。但要看 UI 动效（执行中/完成/失败
三种状态、并行分工 lane 徽标、多级汇聚连线），需要一个能真正跑起来、又不花钱的项目。

做法：绕开规划链路（那一步必须用模型），直接把项目与任务写库，
capability 全部选 native 运行时自带的工具（纯 Python：socket / urllib / os），
执行器注册成 kind=native。整条链路一次外部 API 都不碰。

这个「复杂版」相对旧版（4 任务＝3 并行 + 1 汇聚）的升级
------------------------------------------------------
- 14 个任务，分 3 条并行分工 lane（暴露面侦察 / 路径与资产 / 内容分析）
- 两级汇聚：每条 lane 先各自汇总 → 顶层再做「风险评估 + 总报告」
- 任务带 lane / lane_label，画布上显示「第几路」徽标
- 仍保持零成本：只用 native 工具，0 次模型调用

显式规避的坑
------------
- 不用 `report_writing` / `report` / `orchestrate` 这类元能力：按 registry 的路由规则
  元任务只派给主 Agent，那就落到 DeepSeek Harness 身上，又开始烧钱了。
- 不声明 `agent_task`：那是外部终端的活，native 不该跟桥抢。
- 目标全部指向 127.0.0.1:8000（平台自己），不碰任何外部地址。
- `port_scan` 的参数是 target（"host:port" 或 URL），不是 host —— 写成 host 会
  报「无法解析目标主机」。端口给满 200 个：并发上限 32，每个未开端口要等
  0.6s 超时，约 7 批 × 0.6s ≈ 4 秒，running 状态能停留住，看得清呼吸动效。
"""
from __future__ import annotations

import json
import sys

sys.path.insert(0, ".")

from backend import db  # noqa: E402

AGENT_ID = "ag_local_free"
AGENT_NAME = "本地执行器（零成本）"
# native 运行时实打实有实现的工具，见 backend/runtimes.py 的 NATIVE_TOOLS
CAPS = ["recon", "port_scan", "header_audit", "http_probe", "path_discover",
        "text_summarize", "analysis", "risk_assess", "file_inventory"]

# 端口扫描给 200 个（服务端上限就是 200）：并发 32，未开端口等 0.6s 超时，
# 约 4 秒跑完，running 状态停留得足够久。
SCAN_PORTS = list(range(8000, 8025)) + list(range(9000, 9200))
SENSITIVE_PATHS = ["/.git/config", "/.env", "/admin", "/api/", "/static/style.css",
                   "/robots.txt", "/login", "/console", "/.aws/credentials"]

# DAG 规格：(key, 标题, capability, payload, 依赖的 key 列表, lane, lane_label)
# lane=None 表示不属于任何分工路（顶层汇聚）。branch 的 port_scan 拖久一点好看出动效。
SPECS = [
    # ── Lane 1 · 暴露面侦察 ──
    ("e1", "侦察本机服务拓扑", "recon", {"target": "http://127.0.0.1:8000"}, [], 1, "暴露面侦察"),
    ("e2", "扫描监听端口", "port_scan", {"target": "127.0.0.1:8000", "ports": SCAN_PORTS}, [], 1, "暴露面侦察"),
    ("e3", "审计 HTTP 响应头", "header_audit", {"target": "http://127.0.0.1:8000"}, [], 1, "暴露面侦察"),
    ("e4", "扫描常见服务端口", "port_scan", {"target": "127.0.0.1:8000", "ports": list(range(8080, 8280))}, [], 1, "暴露面侦察"),
    # ── Lane 2 · 路径与资产 ──
    ("p1", "探测存活接口", "http_probe", {"target": "http://127.0.0.1:8000", "path": "/api/projects"}, [], 2, "路径与资产"),
    ("p2", "枚举敏感路径", "path_discover", {"target": "http://127.0.0.1:8000", "paths": SENSITIVE_PATHS}, [], 2, "路径与资产"),
    ("p3", "盘点本地输出目录", "file_inventory", {"path": "."}, [], 2, "路径与资产"),
    # ── Lane 3 · 内容与分析（叶子全用「目标/路径驱动」工具，保证有真实输出；
    #    `analysis`/`text_summarize` 在无上游时会占位输出被审查驳回，故只放在汇聚层）──
    ("c1", "探测任务接口", "http_probe", {"target": "http://127.0.0.1:8000", "path": "/api/tasks"}, [], 3, "内容分析"),
    ("c2", "审计接口响应头", "header_audit", {"target": "http://127.0.0.1:8000"}, [], 3, "内容分析"),
    ("c3", "收集域名与地址", "recon", {"target": "http://127.0.0.1:8000"}, [], 3, "内容分析"),
    # ── 一级汇聚：每条 lane 各自汇总 ──
    ("m1", "汇总·暴露面", "text_summarize", {}, ["e1", "e2", "e3"], 1, "暴露面侦察"),
    ("m2", "汇总·路径资产", "text_summarize", {}, ["p1", "p2", "p3"], 2, "路径与资产"),
    ("m3", "汇总·内容分析", "text_summarize", {}, ["c1", "c2", "c3"], 3, "内容分析"),
    # ── 二级汇聚：顶层风险评估 + 总报告 ──
    ("f1", "生成风险评估", "risk_assess", {}, ["m1", "m2", "m3"], None, None),
    ("f2", "生成自检总报告", "text_summarize", {}, ["m1", "m2", "m3", "f1"], None, None),
]


def ensure_agent() -> str:
    row = db.q1("SELECT id FROM agents WHERE id=?", (AGENT_ID,))
    if row:
        # agents 表没有 updated_at 列（只有 last_health_at），别照别的表抄
        db.x("UPDATE agents SET status='online', capabilities=?, last_health_at=? WHERE id=?",
             (db.jdumps(CAPS), db.now(), AGENT_ID))
        return AGENT_ID
    db.insert(
        "INSERT INTO agents(id, name, kind, endpoint, capabilities, tools, status, "
        "max_concurrency, registered_at, last_health_at, meta, role, parent_id) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (AGENT_ID, AGENT_NAME, "native", "", db.jdumps(CAPS), db.jdumps([]), "online",
         4, db.now(), db.now(), db.jdumps({"runtime": "native", "zero_cost": True}),
         "worker", ""),
    )
    db.x("INSERT OR IGNORE INTO agent_metrics(agent_id, updated_at) VALUES(?,?)",
         (AGENT_ID, db.now()))
    return AGENT_ID


def main() -> int:
    db.init_db()
    ensure_agent()

    # 幂等：同名演示项目先清掉，避免反复跑堆一堆
    old = db.q("SELECT id FROM projects WHERE name LIKE '动效演示%'")
    for p in old:
        db.x("DELETE FROM task_edges WHERE task_id IN (SELECT id FROM tasks WHERE project_id=?)", (p["id"],))
        db.x("DELETE FROM executions WHERE task_id IN (SELECT id FROM tasks WHERE project_id=?)", (p["id"],))
        db.x("DELETE FROM tasks WHERE project_id=?", (p["id"],))
        db.x("DELETE FROM projects WHERE id=?", (p["id"],))
    if old:
        print(f"  清掉 {len(old)} 个旧的演示项目")

    pid = db.new_id("pj")
    db.insert(
        "INSERT INTO projects(id, name, goal, targets, status, mode, roe, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (pid, "动效演示·深度自检（零成本）",
         "对本机平台做一次多路并行自检：暴露面侦察、路径与资产探测、内容分析三线并行，"
         "各自汇总后再做风险评估与总报告。全部由本地工具执行，不调用任何模型。",
         db.jdumps(["http://127.0.0.1:8000"]), "Running", "agent", "", db.now(), db.now()),
    )

    ids: dict[str, str] = {}
    for i, (key, title, cap, payload, deps, lane, lane_label) in enumerate(SPECS):
        tid = db.new_id("tk")
        ids[key] = tid
        # lane / lane_label 写进 payload：nodeHtml() 从 payload 里读（见 backend/db.py）
        pld = dict(payload)
        if lane is not None:
            pld["lane"] = lane
            pld["lane_label"] = lane_label
        db.insert(
            "INSERT INTO tasks(id, project_id, title, description, task_type, capability, status, "
            "priority, risk, payload, meta, created_at, updated_at, objective, deliverable, acceptance) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, pid, title, title, "generic", cap,
             "Blocked" if deps else "Ready", 5, "passive",
             db.jdumps(pld),
             db.jdumps({"plan_version": 1, "order": i, "zero_cost": True,
                        "lane": lane, "lane_label": lane_label}),
             db.now(), db.now(), title, "自检结论", "产出非空"),
        )

    for key, _title, _cap, _payload, deps, _lane, _ll in SPECS:
        for dep in deps:
            db.x("INSERT OR IGNORE INTO task_edges(task_id, depends_on) VALUES(?,?)",
                 (ids[key], ids[dep]))

    n_leaf = sum(1 for s in SPECS if not s[4])
    print(f"  项目: {pid}")
    print(f"  任务: {len(SPECS)} 个（{n_leaf} 叶子 + {len(SPECS)-n_leaf} 汇聚，分 3 路 lane）")
    print(f"  执行器: {AGENT_NAME}（kind=native，纯本地，0 次模型调用）")
    print()
    # 路由里没有 "project" 这个视图（app.js 的 VIEWS 只有 tasks 等），
    # 写 #/project/<id> 会被 route() 回退到控制总览，看着像项目没建成功。
    # 正确入口是 #/tasks；新项目是列表第一项，loadProjects() 会默认选中它。
    print(f"  项目 ID: {pid}")
    print("  打开看效果: http://127.0.0.1:8000/#/tasks  （会话列表里选『动效演示·深度自检（零成本）』）")
    print(f"  想持续看到 Running: python tools/demo_loop.py --gap 4 --batch 3")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
