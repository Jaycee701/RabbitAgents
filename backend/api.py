"""HTTP API + SSE + 静态资源。标准库 ThreadingHTTPServer，无第三方框架。"""
from __future__ import annotations

import json
import mimetypes
import os
import re
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse, urlsplit

from . import (api_config, attackgraph, auth, assets, catalog, config, db, engine, mcp, memory,
               metrics, policy, pricing, quota, registry, retry_policy, reviewgate, security,
               skills, steer, templates, todolist, traces, traffic, workers)
from .dag import build_edges, layers
from .events import bus
from .master import master, planner, reporter, supervisor

ROUTES: list[tuple[str, re.Pattern, str]] = []

# 请求体上限：这是本机控制台，正常请求都是小 JSON。给一个大而不至于被一个
# 恶意/写错的客户端撑爆内存的阈值，而不是按 Content-Length 无限读。
MAX_BODY = 4 * 1024 * 1024


class BadRequest(Exception):
    """请求本身不合法（参数格式 / 体过大 / 来源不匹配），统一映射成 400。"""

    status = 400


class Forbidden(BadRequest):
    """来源校验失败（Host / Origin），映射成 403。"""

    status = 403


def _limit(query: dict, key: str = "limit", default: int = 100, hi: int = 500) -> int:
    """把 query 里的数字参数解析成有界整数；非法值返回 400 而不是 500。"""
    raw = (query.get(key) or [str(default)])[0]
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise BadRequest(f"{key} 必须是整数")
    if value < 1:
        raise BadRequest(f"{key} 必须大于 0")
    return min(value, hi)


def _offset(query: dict, key: str = "offset", hi: int = 100000) -> int:
    """翻页偏移。0 是合法值（第一页），所以不能复用 _limit 的「必须大于 0」。"""
    raw = (query.get(key) or ["0"])[0]
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise BadRequest(f"{key} 必须是整数")
    if value < 0:
        raise BadRequest(f"{key} 不能为负数")
    return min(value, hi)


def _redact_settings(body: dict | None) -> dict:
    """审计里的配置项要去掉密钥明文 —— 审计表是只读可查的，不能成为密钥的副本。

    ROE 模板不是密钥，但可能上万字；审计里只记长度，正文留在 settings 表。
    """
    out: dict[str, object] = {}
    for key, value in (body or {}).items():
        k = str(key).strip()
        if k in SECRET_KEYS:
            out[key] = "***"
        elif k == "roe.default_template":
            out[key] = f"<roe template: {len(str(value))} chars>"
        else:
            out[key] = value
    return out


# 本机回环对端：单机模式下不验令牌，所以「高危本地操作」只能用来源地址限。
_LOOPBACK_PEERS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost"})


def _allow_remote_admin(ctx) -> bool:
    """当前请求能否执行「高危本地操作」（起进程 / 读密钥 / 装桥）。

    默认只允许本机回环：一旦用 `--host 0.0.0.0` 对外提供服务，设置页的
    「查看密钥」与「接入 stdio MCP / 探测 CLI」就等于把本机的进程启动与密钥
    读取暴露给同网段任何人 —— 单机模式没有令牌门禁，这条是唯一的闸。
    确实需要远程管理时，显式设 RABBIT_ALLOW_REMOTE_ADMIN=1。
    """
    if os.environ.get("RABBIT_ALLOW_REMOTE_ADMIN", "").strip() == "1":
        return True
    addr = getattr(getattr(ctx, "handler", None), "client_address", None) or ("127.0.0.1",)
    try:
        peer = str(addr[0] or "").strip().lower()
    except (TypeError, IndexError):
        peer = ""
    return peer in _LOOPBACK_PEERS


def route(method: str, pattern: str):
    def wrapper(fn):
        ROUTES.append((method, re.compile("^" + pattern + "$"), fn.__name__))
        return fn

    return wrapper


def _clean_task(row: dict) -> dict:
    """任务序列化。

    直接复用 db.parse_task —— 之前这里自己解析了一遍 JSON 字段，
    结果 parse_task 后来加的字段（lane / lane_key / constraints 等）就漏了，
    表现为前端看到「lane=-」。两处解析必然漂移，只留一处。

    token 相关三个数字由 engine._record_usage 写库时就算好了（`tokens_total`
    存的就是归一后的总额），这里只补一个前端好用的「有没有上报」布尔。
    """
    item = db.parse_task(row) or dict(row)
    item["tokens_total"] = int(item.get("tokens_total") or 0)
    item["tokens_prompt"] = int(item.get("tokens_prompt") or 0)
    item["tokens_completion"] = int(item.get("tokens_completion") or 0)
    item["tokens_cache"] = int(item.get("tokens_cache") or 0)
    item["tokens_reported"] = int(item.get("tokens_reported") or 0)
    # 「跑过但没报用量」≠「花了 0」：前者界面上必须显示未上报。
    item["tokens_known"] = item["tokens_reported"] > 0
    return item


# 列表投影的单条输出上限。任务 output 动辄上百 KB（一次扫描的完整文本），
# 22 条就能把 /api/tasks 顶到 1.7MB —— 而列表页只用到状态和第一行。
TASK_LIST_OUTPUT_CHARS = 240


def _slim_task(task: dict) -> dict:
    """列表用投影：砍掉重字段，但**不砍字段名**，调用方代码不用改。

    砍的两块：
      - ``output``：保留前 240 字（列表只显示第一行），另给 ``output_chars``
        和 ``output_clipped``，前端要展开就得去详情接口取全文；
      - ``output_data``：整个不带（含 findings 原文、原始工具回包），
        只给 ``findings_count`` —— 列表上没人渲染它，但它占了响应体积的三分之一。

    详情接口 ``GET /api/tasks/<id>`` 仍然返回完整内容，这是唯一真相来源。
    """
    item = dict(task)
    text = str(item.get("output") or "")
    item["output_chars"] = len(text)
    item["output_clipped"] = len(text) > TASK_LIST_OUTPUT_CHARS
    if item["output_clipped"]:
        item["output"] = text[:TASK_LIST_OUTPUT_CHARS]
    data = item.get("output_data")
    if isinstance(data, str):
        data = db.jloads(data, {})
    found = data.get("findings") if isinstance(data, dict) else None
    item["output_data"] = {}
    item["findings_count"] = len(found) if isinstance(found, list) else 0
    return item


def _clean_project(row: dict) -> dict:
    item = dict(row)
    item["targets"] = db.jloads(item.get("targets"), [])
    # 凭据值绝不回显：只给键名（前端显示"已配置 N 项"）。
    creds = db.jloads(item.get("credentials"), {})
    item["credential_keys"] = [str(k) for k in (creds or {})]
    item.pop("credentials", None)
    # 勾选的 MCP Server 名（前端回显用）
    item["mcp_servers"] = db.jloads(item.get("mcp_servers"), [])
    return item


# -------- 业务处理 --------

@route("GET", r"/api/health")
def api_health(ctx):
    return {"ok": True, "version": config.VERSION, "time": db.now(),
            "db": str(config.DB_PATH), "inflight": engine.orchestrator.inflight,
            "subscribers": bus.subscriber_count}


@route("GET", r"/api/overview")
def api_overview(ctx):
    projects = [_clean_project(p) for p in db.q("SELECT * FROM projects ORDER BY created_at DESC LIMIT 12")]
    for project in projects:
        stats = {
            r["status"]: r["n"]
            for r in db.q("SELECT status, COUNT(*) AS n FROM tasks WHERE project_id=? GROUP BY status", (project["id"],))
        }
        project["task_stats"] = stats
        project["task_total"] = sum(stats.values())
    counts = {s: 0 for s in config.TASK_STATES}
    for row in db.q("SELECT status, COUNT(*) AS n FROM tasks GROUP BY status"):
        counts[row["status"]] = row["n"]
    agents = registry.list_agents()
    executions = db.q("SELECT status, COUNT(*) AS n, AVG(latency_ms) AS avg FROM executions GROUP BY status")
    total_exec = sum(e["n"] for e in executions)
    ok_exec = sum(e["n"] for e in executions if e["status"] == "Succeeded")
    avg_latency = int(sum((e["avg"] or 0) * e["n"] for e in executions) / total_exec) if total_exec else 0
    # 用量总账：现在真的会有数了（执行器回报的用量也记进 llm_usage），
    # 之前这张表一直是 0 行 —— 因为平台自己从不调模型，而真正烧钱的
    # 是外部 CLI，没人给它记账。
    use = quota.summary()
    return {
        "counts": {
            "projects": len(db.q("SELECT id FROM projects")),
            "tasks": sum(counts.values()),
            "agents_online": sum(1 for a in agents if a["status"] in ("online", "busy")),
            "agents_total": len(agents),
            "executions": total_exec,
            "success_rate": round(ok_exec / total_exec, 3) if total_exec else 0,
            "avg_latency_ms": avg_latency,
            "pending_approvals": len(security.pending()),
            "pending_memories": len(db.q("SELECT id FROM memories WHERE status='pending'")),
            "inflight": engine.orchestrator.inflight,
            # 全局头条总数：与任务卡同源（归一后的 total，含缓存），
            # 不再用 prompt+completion 另算一份口径 —— 用户最反感两处对不上。
            "tokens_total": use["total_tokens"],
            "tokens_prompt": use["prompt_tokens"],
            "tokens_completion": use["completion_tokens"],
            "tokens_calls": use["calls"],
            "cost_usd": use["cost_usd"],
        },
        "task_states": counts,
        "projects": projects,
        "agents": agents,
        "events": bus.recent(40),
        "master": master.snapshot(),
    }


@route("GET", r"/api/projects")
def api_projects(ctx):
    rows = db.q("SELECT * FROM projects ORDER BY created_at DESC")
    if not rows:
        return {"projects": []}
    # 任务状态统计一次取回（按项目分组）——以前每个项目一条 GROUP BY，
    # 项目一多就是 N+1（2026-12-02 优化）。
    ids = [r["id"] for r in rows]
    placeholders = ",".join("?" * len(ids))
    stats_by_project: dict[str, dict[str, int]] = {}
    for r in db.q(
        f"SELECT project_id, status, COUNT(*) AS n FROM tasks "
        f"WHERE project_id IN ({placeholders}) GROUP BY project_id, status",
        ids,
    ):
        stats_by_project.setdefault(r["project_id"], {})[r["status"]] = r["n"]
    out = []
    for row in rows:
        project = _clean_project(row)
        stats = stats_by_project.get(project["id"], {})
        project["task_stats"] = stats
        project["task_total"] = sum(stats.values())
        out.append(project)
    return {"projects": out}


def _purge_project(pid: str) -> None:
    """删除项目及其任务/执行/报告/审批/计划版本（事件与审计保留）。"""
    # 删之前先落一份分析快照：覆盖表与分工理由只存在事件流里，
    # 删完界面上就没入口了。归档失败不能阻断删除（否则会话删不掉）。
    try:
        from . import archive

        archive.dump(pid)
    except Exception:  # noqa: BLE001
        pass
    # findings / events 必须一起清：它们都带 project_id 且装着证据正文与回包报文，
    # 漏掉就会留下「项目没了、谁都查不到、也永远清不掉」的孤儿敏感数据。
    # 实测（2026-11-25）：删一个只含 1 finding / 1 event 的项目，
    # API 返回 200、projects 行消失，这两张表却各留下 1 条（events 还被删除动作
    # 自己又写了一条，共 2 条）。删除操作本身的审计走 audit 表，不依赖 events。
    with db.tx():
        for table in ("task_edges", "executions", "tasks", "reports", "approvals",
                      "plan_versions", "traffic_log", "verdict_log", "findings", "payloads", "events"):
            if table == "task_edges":
                db.x("DELETE FROM task_edges WHERE task_id IN (SELECT id FROM tasks WHERE project_id=?)", (pid,))
            else:
                # traffic_log / verdict_log / payloads 也要清：避免孤儿敏感数据残留
                db.x(f"DELETE FROM {table} WHERE project_id=?", (pid,))
        db.x("DELETE FROM memories WHERE project_id=?", (pid,))
        db.x("DELETE FROM settings WHERE key IN (?, ?)", (f"loop.round:{pid}", f"loop.done:{pid}"))
        _purge_project_assets(pid)
        db.x("DELETE FROM projects WHERE id=?", (pid,))
    # 上面删掉了 executions，agent_metrics 是只增累加器不会回滚。
    # 不重算的话界面成功率会保留已删执行的假数据，路由排序也跟着错。
    from . import registry
    registry.rebuild_metrics()


def _purge_project_assets(pid: str) -> None:
    """删项目时清掉它的资产关联，并回收「只被它引用」的资产行。

    `assets` 是**跨项目共享**的真值库，所以不能整批删 —— 别的项目还引用着的
    必须留着，否则删一个项目会把共用资产从别人的资产表里抹掉。
    反过来也不能只删 `project_assets`：项目删了、`assets` 行留着，就成了
    谁都看不到、也永远清不掉的垃圾（`/api/assets` 全局视图还会把它们算进总数）。

    所以顺序是：先记下本项目关联的资产 → 断关联 → 逐个看还有没有主。
    """
    linked = [r["asset_id"] for r in db.q("SELECT asset_id FROM project_assets WHERE project_id=?", (pid,))]
    if not linked:
        return
    db.x("DELETE FROM project_assets WHERE project_id=?", (pid,))
    for aid in linked:
        if not db.q1("SELECT 1 AS alive FROM project_assets WHERE asset_id=?", (aid,)):
            db.x("DELETE FROM assets WHERE id=?", (aid,))


@route("POST", r"/api/projects")
def api_create_project(ctx):
    body = ctx.body
    name = str(body.get("name") or "").strip()
    goal = str(body.get("goal") or "").strip()
    targets = body.get("targets") or []
    if isinstance(targets, str):
        targets = [t.strip() for t in re.split(r"[,\n;]", targets) if t.strip()]
    if not isinstance(targets, list):
        return ctx.error("targets 必须是数组或字符串", 400)
    # 统一成字符串：以前 dict/数字直接进库，后面 normalize_target 调 .strip() 会 500
    targets = [str(t).strip() for t in targets if str(t).strip()][:50]
    if not name or not goal:
        return ctx.error("name 与 goal 必填", 400)
    # 前置校验：安全评估类目标没有授权范围，跑起来必然在 http_probe 处整链失败
    if not targets and planner.classify(goal) == "security":
        return ctx.error(
            "这是安全评估类目标，必须填写至少一个授权目标（targets），否则无法确定扫描范围", 400
        )
    project_id = db.new_id("pj")
    # 交战规则（ROE）：用户可自定义；不填就用「系统设置 → 交战规则」里的
    # 默认模板（没配过则用内置模板），按授权范围渲染。之后每次派发都会强制注入
    # 任务上下文（engine._context）。
    roe = str(body.get("roe") or "").strip()[:20000] or engine.default_roe(
        targets, name=name, goal=goal)

    # 登录凭据（选填）：新建项目时一并带入，省得再去「项目流程 → 结果卡 → 项目凭据」配一遍。
    # 格式与 PUT /api/projects/<id>/credentials 完全一致：{键: "值"}，值限 4000 字符。
    raw_creds = body.get("credentials") or {}
    clean_creds: dict[str, dict] = {}
    if isinstance(raw_creds, dict) and len(raw_creds) <= 20:
        for key, value in raw_creds.items():
            k = str(key).strip()[:60]
            v = str(value or "").strip()
            if k and v:
                clean_creds[k] = {"value": v[:4000], "updated_at": db.now()}
    elif raw_creds and not isinstance(raw_creds, dict):
        return ctx.error("credentials 必须是对象", 400)
    # 登录凭据必须用户名/密码成对。只给一半是无效凭据：留着它并追加「登录后测试」
    # 指令只会让主 Agent 拿着半套信息去登录，反而困惑。整体丢弃，等同于未配置。
    if clean_creds and ("username" in clean_creds) != ("password" in clean_creds):
        clean_creds = {}

    # 本项目启用的 MCP Server（选填）：按 Server 勾选，不是逐个工具挑。
    # 只保留当前确实已登记且启用的 Server 名，防止瞎填的名字进规划提示词。
    raw_srv = body.get("mcp_servers") or []
    if isinstance(raw_srv, str):
        raw_srv = [x.strip() for x in re.split(r"[\n,]", raw_srv) if x.strip()]
    if not isinstance(raw_srv, list):
        return ctx.error("mcp_servers 必须是数组", 400)
    known_servers = {s["name"] for s in mcp.list_servers(only_enabled=True)}
    clean_servers = [str(x).strip() for x in raw_srv[:50] if str(x).strip() in known_servers]

    # 有凭据时在 goal 末尾追加一句使用指令：凭据只是「情报」，不写这句话的话
    # 主 Agent 可能只测未认证面（2026-11-19 实测确认凭据会被注入 context 但没有使用指令）。
    # 只授权「认证后测试」，不替用户扩大范围，也不强制爆破。
    final_goal = goal[:2000]
    if clean_creds:
        hint = ("\n\n[已提供本项目测试账号凭据（见项目凭据，值不回显）]"
                "请在授权范围内先使用该凭据登录，再对登录后的功能做认证态测试"
                "（会话、越权、CSRF 等）；仅做非破坏性验证，不进行密码爆破或撞库。")
        final_goal = (final_goal + hint)[:6000]

    db.insert(
        "INSERT INTO projects(id, name, goal, targets, status, mode, roe, credentials, mcp_servers, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (project_id, name[:120], final_goal, db.jdumps(targets), "Draft", "pending", roe,
         db.jdumps(clean_creds) if clean_creds else "", db.jdumps(clean_servers), db.now(), db.now()),
    )
    db.audit("operator", "project.create", project_id,
             {"name": name, "targets": targets, "credential_keys": list(clean_creds)})
    bus.publish("project.created", f"新建项目：{name}", project_id=project_id, actor="operator",
                payload={"targets": targets})
    project = _clean_project(db.q1("SELECT * FROM projects WHERE id=?", (project_id,)))
    launch_info: dict = {}
    if body.get("autostart", True):
        try:
            launch_info = engine.orchestrator.launch(project_id) or {}
        except Exception as exc:  # noqa: BLE001
            # 启动失败就回滚：项目还没跑起来，留着只会让用户重试时多一条空会话
            # （更糟的是：他再点一次创建，就多出一份重复任务）。
            _purge_project(project_id)
            # 项目已被回滚清除：事件不能再挂 project_id，否则就成了谁都查不到、
            # 也永远清不掉的孤儿事件（前端按 payload.project_id 展示即可）。
            bus.publish("project.create_failed", f"项目创建失败：{exc}", project_id=None,
                        actor="operator", level="error", payload={"project_id": project_id})
            # 统一用 500 回「创建失败」，与 core.plan_project 的报错口径保持一致
            # （缺主 Agent、无可用 Agent、计划解析失败都走这里）。语义上「前置条件
            # 不满足」更接近 409，但改状态码等于改对外契约，需要同步测试与文档，
            # 不在发版前动。详见 docs 里的后续改进项。
            return ctx.error(f"项目创建失败：{exc}", 500)
        project = _clean_project(db.q1("SELECT * FROM projects WHERE id=?", (project_id,)))
    # launch 结果要回给前端：拉取型主 Agent 的规划是异步的，
    # 前端得知道「现在是等它拆解」，而不是以为出了问题。
    return {"project": project, "launch": launch_info}


@route("GET", r"/api/projects/([\w\-]+)")
def api_project(ctx, pid):
    row = db.q1("SELECT * FROM projects WHERE id=?", (pid,))
    if not row:
        return ctx.error("项目不存在", 404)
    project = _clean_project(row)
    # 看板只渲染任务表格（第一行输出 + 状态），不需要完整 output/output_data。
    # 详情走 GET /api/tasks/<id>，那里是唯一返回全文的地方。
    tasks = [_slim_task(_clean_task(t)) for t in db.q(
        "SELECT * FROM tasks WHERE project_id=? ORDER BY created_at", (pid,))]
    project["tasks"] = tasks
    project["edges"] = db.q("SELECT task_id, depends_on FROM task_edges WHERE task_id IN (SELECT id FROM tasks WHERE project_id=?)", (pid,))
    # 附加每个任务最近一次执行的耗时与轮次（工具调用步数）：一次扫描同时取
    # 两列 —— 以前扫两遍（latency 一遍、steps 一遍），大项目白付一倍 IO（2026-12-02 优化）。
    last_latency: dict[str, int] = {}
    rounds: dict[str, int] = {}
    # 轮次只数括号个数，不把 steps 文本拉回 Python 再 json.loads：
    # steps 是每条几百 KB 的大字段，以前整表反序列化只为得一个长度。
    for row in db.q(
        "SELECT task_id, latency_ms, "
        "CASE WHEN steps IS NULL OR steps='' THEN 0 "
        "     WHEN json_valid(steps) THEN json_array_length(steps) "
        "     ELSE 0 END AS step_count "
        "FROM executions WHERE project_id=? ORDER BY started_at",
        (pid,),
    ):
        last_latency[row["task_id"]] = row["latency_ms"] or 0
        rounds[str(row["task_id"])] = int(row.get("step_count") or 0)
    for task in project["tasks"]:
        task["latency_ms"] = last_latency.get(task["id"], 0)
        task["rounds"] = rounds.get(task["id"], 0)
    project["report"] = db.q1("SELECT id, title, version, created_at FROM reports WHERE project_id=? ORDER BY version DESC LIMIT 1", (pid,))
    project["approvals"] = db.q("SELECT * FROM approvals WHERE project_id=? ORDER BY requested_at DESC", (pid,))
    project["tokens"] = _project_tokens(project["tasks"], pid)
    return {"project": project}


def _project_tokens(tasks: list[dict], pid: str) -> dict:
    """项目级 token 汇总：任务合计 + 账上实付 + 有多少任务根本没报用量。

    三个数各有各的用处，混成一个会误导：
      - ``tasks_total`` 只加**任务上能看到的**（任务卡/表格加起来对得上）；
      - ``spent`` 是 llm_usage 的账（含主 Agent 规划那部分 —— 规划任务落库后
        自毁，所以它不在任务列表里，但钱是真花了）；
      - ``unreported`` 是「跑过却没报用量」的任务数。不给出这个数，
        用户会把「合计偏小」当成统计漏了，而实际是执行器没上报。
    """
    tasks_total = sum(int(t.get("tokens_total") or 0) for t in tasks)
    reported = sum(1 for t in tasks if int(t.get("tokens_reported") or 0) > 0)
    ran = sum(1 for t in tasks if int(t.get("attempts") or 0) > 0)
    # 计费口径：缓存单价约为新输入的 1/10，直接累加 total 会把账单放大数倍。
    # 用户看到「2000 万 token」的第一反应是"在烧钱"，实际 88% 是缓存命中。
    # 主视图给 billable，明细里仍保留原始四项（谁也不藏）。
    agg = db.q1(
        "SELECT SUM(tokens_prompt) p, SUM(tokens_completion) c, SUM(tokens_cache) k "
        "FROM executions WHERE project_id=?",
        (pid,),
    ) or {}
    _p = int(agg.get("p") or 0)
    _c = int(agg.get("c") or 0)
    _k = int(agg.get("k") or 0)
    return {
        "tasks_total": tasks_total,
        "spent": quota.project_tokens(pid),
        "cost_usd": quota.project_cost(pid),
        "prompt": _p,
        "completion": _c,
        "cache": _k,
        "billable": int(_p + _c + _k * 0.1),
        "reported_tasks": reported,
        "ran_tasks": ran,
        "unreported": max(0, ran - reported),
    }


@route("POST", r"/api/projects/([\w\-]+)/launch")
def api_launch(ctx, pid):
    try:
        return {"result": engine.orchestrator.launch(pid)}
    except ValueError as exc:
        return ctx.error(str(exc), 404)
    except RuntimeError as exc:
        return ctx.error(str(exc), 500)


@route("POST", r"/api/projects/([\w\-]+)/cancel")
def api_cancel(ctx, pid):
    """取消项目 —— 必须给理由。

    实测那个项目最后停在 Cancelled，paused_reason 是空的：事后没人说得清
    「为什么放弃、断在哪一步」。取消是交付的另一种终态，得留下判断依据。
    """
    reason = str((ctx.body or {}).get("reason") or "").strip()
    if len(reason) < 4:
        return ctx.error("取消项目必须说明理由（reason 至少 4 个字），便于事后追溯断点", 400)
    cancelled = engine.orchestrator.cancel_project(pid, reason=reason, actor="operator")
    db.audit("operator", "project.cancelled", pid, {"reason": reason, "tasks": cancelled})
    return {"cancelled_tasks": cancelled, "reason": reason}


@route("POST", r"/api/projects/([\w\-]+)/retry-failed")
def api_project_retry_failed(ctx, pid):
    """把项目里所有失败任务一次性重新排队。

    「失败了为什么不能自动重新发」的另一半：平台会自动重发（默认 3 次，
    见 engine._auto_requeue），但预算用完就必须有人拍板 —— 因为它面对的是
    「重发多少次都一样」的处境。预算用完的常见原因是外部条件（桥崩了、
    CLI 卡住、网络断了），条件恢复后一条命令就该让整批活继续，
    不该让用户逐个点开任务弹窗点「重新排队」。
    """
    if not db.q1("SELECT id FROM projects WHERE id=?", (pid,)):
        return ctx.error("会话不存在", 404)
    rows = db.q("SELECT id FROM tasks WHERE project_id=? AND status='Failed' ORDER BY created_at", (pid,))
    requeued: list[str] = []
    for row in rows:
        # kick=False：批量重排最后统一 tick 一次，不必每个任务开一条调度线程
        if engine.orchestrator.retry_task(row["id"], kick=False):
            requeued.append(row["id"])
    if requeued:
        engine.orchestrator.kick()
    bus.publish(
        "project.retry_failed",
        f"失败任务批量重新排队：{len(requeued)} 个",
        project_id=pid, actor="operator",
        payload={"requeued": len(requeued), "task_ids": requeued},
    )
    return {"requeued": len(requeued), "task_ids": requeued}


@route("DELETE", r"/api/projects/([\w\-]+)")
def api_delete_project(ctx, pid):
    row = db.q1("SELECT id, name, status FROM projects WHERE id=?", (pid,))
    if not row:
        return ctx.error("会话不存在", 404)
    if row["status"] in ("Planning", "Running", "Reviewing"):
        engine.orchestrator.cancel_project(pid, reason="删除会话前自动停止运行中的任务", actor="operator")
    _purge_project(pid)
    db.audit("operator", "project.delete", pid, {"name": row["name"], "status": row["status"]})
    # 项目行已被 _purge_project 删除：删除事件必须挂全局（project_id=None），
    # 否则会往刚清空的 events 里写回一条带 project_id 的孤儿记录。
    # 前端要关联项目名就从 payload.project_id 取，不必依赖事件列。
    bus.publish(
        "project.deleted",
        f"会话已删除：{row['name']}（{row['status']}）",
        project_id=None, actor="operator",
        payload={"project_id": pid, "name": row["name"], "status": row["status"]},
    )
    return {"ok": True, "id": pid, "name": row["name"]}


@route("GET", r"/api/projects/([\w\-]+)/roe")
def api_project_roe(ctx, pid):
    row = db.q1("SELECT roe FROM projects WHERE id=?", (pid,))
    if not row:
        return ctx.error("项目不存在", 404)
    return {"project_id": pid, "roe": row.get("roe") or ""}


@route("PUT", r"/api/projects/([\w\-]+)/roe")
def api_update_roe(ctx, pid):
    row = db.q1("SELECT id, name FROM projects WHERE id=?", (pid,))
    if not row:
        return ctx.error("项目不存在", 404)
    roe = str(ctx.body.get("roe") or "").strip()[:20000]
    db.x("UPDATE projects SET roe=?, updated_at=? WHERE id=?", (roe, db.now(), pid))
    db.audit("operator", "project.roe_update", pid, {"length": len(roe)})
    bus.publish("project.roe_updated", "交战规则（ROE）已更新，后续任务按新规则执行",
                project_id=pid, actor="operator")
    return {"project_id": pid, "roe": roe}


@route("GET", r"/api/projects/([\w\-]+)/credentials")
def api_project_credentials(ctx, pid):
    row = db.q1("SELECT credentials FROM projects WHERE id=?", (pid,))
    if not row:
        return ctx.error("项目不存在", 404)
    creds = db.jloads(row.get("credentials"), {})
    # 只回键名 + 掩码：凭据值绝不回显给浏览器
    masked = {str(k): "***" for k in (creds or {})}
    return {"project_id": pid, "credentials": masked, "count": len(masked)}


@route("PUT", r"/api/projects/([\w\-]+)/credentials")
def api_update_credentials(ctx, pid):
    row = db.q1("SELECT id, name FROM projects WHERE id=?", (pid,))
    if not row:
        return ctx.error("项目不存在", 404)
    raw = ctx.body.get("credentials")
    if raw is None:
        return ctx.error("credentials 必填", 400)
    if not isinstance(raw, dict):
        return ctx.error("credentials 必须是对象", 400)
    if len(raw) > 20:
        return ctx.error("凭据条目过多（上限 20）", 400)
    clean: dict[str, dict] = {}
    for key, value in raw.items():
        name = str(key).strip()[:60]
        if not name:
            continue
        text = str(value or "")
        if len(text) > 4000:
            return ctx.error(f"凭据 {name} 过长（上限 4000 字符）", 400)
        clean[name] = {"value": text, "updated_at": db.now()}
    db.x("UPDATE projects SET credentials=?, updated_at=? WHERE id=?",
         (db.jdumps(clean), db.now(), pid))
    db.audit("operator", "project.credentials_update", pid,
             {"keys": list(clean.keys())})  # 只记键名，不记值
    bus.publish("project.credentials_updated",
                f"项目凭据已更新（{len(clean)} 项）", project_id=pid, actor="operator")
    return {"project_id": pid, "count": len(clean)}


# 项目级 MCP 授权：新建项目时可以勾，但**老项目当初没有这个入口** ——
# 2026-11-19 用户问「为什么不让 Agent 调用 MCP」，查下来就是项目建于功能上线前，
# mcp_servers 为 []，规划提示词里一个字都没提，Agent 自然一次都没调过。
# 这里补一个可改入口：勾选只影响**下一次规划**，已派发的任务不会追溯改。
@route("GET", r"/api/projects/([\w\-]+)/mcp-servers")
def api_project_mcp_servers(ctx, pid):
    row = db.q1("SELECT mcp_servers FROM projects WHERE id=?", (pid,))
    if not row:
        return ctx.error("项目不存在", 404)
    picked = db.jloads(row.get("mcp_servers"), [])
    if not isinstance(picked, list):
        picked = []
    available = []
    for srv in mcp.list_servers(only_enabled=True):
        tools = srv.get("tools") or []
        shown = mcp.allowed_tools(tools, srv.get("name"))
        state = str(srv.get("last_status") or "")
        names = [str(t.get("name") or "") for t in shown if t.get("name")]
        if not names:
            # 连不上时 tools 是空的，但白名单是登记过的常量 —— 用兜底，
            # 别让执行端因为「当前探测不到」就完全收不到工具清单。
            # 否则 Burp 晚开一分钟，任务提示词里就一个 MCP 工具都没有。
            names = list(mcp.allowlist_for(str(srv.get("name") or ""))[0])
        available.append({
            "name": str(srv.get("name") or ""),
            "transport": srv.get("transport") or "http",
            "tools": len(tools),
            "visible": len(shown) or len(names),
            # 连接状态要给前端：tools=0 时「0 个工具」和「连不上」是两回事，
            # 前者是配置问题，后者只是 Burp 没开 —— 提示语完全不同。
            "status": state,
            "connected": bool(tools),
            # 白名单内的工具短名：桥要拿它拼「这一步能用哪些 Burp 工具」的说明，
            # 别让执行端自己猜名字（猜错就是一次 400）。
            "tool_names": names,
        })
    return {"project_id": pid, "mcp_servers": picked, "available": available,
            "picked": picked}


@route("PUT", r"/api/projects/([\w\-]+)/mcp-servers")
def api_update_project_mcp_servers(ctx, pid):
    row = db.q1("SELECT id, name, status FROM projects WHERE id=?", (pid,))
    if not row:
        return ctx.error("项目不存在", 404)
    raw = ctx.body.get("mcp_servers")
    if raw is None:
        return ctx.error("mcp_servers 必填", 400)
    if isinstance(raw, str):
        raw = [x.strip() for x in re.split(r"[\n,]", raw) if x.strip()]
    if not isinstance(raw, list):
        return ctx.error("mcp_servers 必须是数组", 400)
    # 只认当前已登记且启用的 Server：瞎填的名字进提示词只会让 Agent 对着空气写步骤
    known = {s["name"] for s in mcp.list_servers(only_enabled=True)}
    clean = [str(x).strip() for x in raw[:50] if str(x).strip() in known]
    db.x("UPDATE projects SET mcp_servers=?, updated_at=? WHERE id=?",
         (db.jdumps(clean), db.now(), pid))
    db.audit("operator", "project.mcp_servers_update", pid, {"servers": clean})
    bus.publish("project.mcp_servers_updated",
                f"项目 MCP 授权已更新（{len(clean)} 个 Server）", project_id=pid, actor="operator")
    return {"project_id": pid, "mcp_servers": clean, "count": len(clean),
            "effective": "next_plan"}


@route("POST", r"/api/projects/([\w\-]+)/tasks")
def api_create_manual_task(ctx, pid):
    body = ctx.body
    try:
        task = engine.orchestrator.create_manual_task(
            pid,
            title=str(body.get("title") or ""),
            capability=str(body.get("capability") or ""),
            description=str(body.get("description") or ""),
            payload=body.get("payload") if isinstance(body.get("payload"), dict) else {},
        )
    except ValueError as exc:
        return ctx.error(str(exc), 400)
    except RuntimeError as exc:
        return ctx.error(str(exc), 409)
    return {"task": task}


@route("GET", r"/api/tasks/([\w\-]+)/children")
def api_task_children(ctx, tid):
    parent = db.q1("SELECT id, project_id, meta FROM tasks WHERE id=?", (tid,))
    if not parent:
        return ctx.error("任务不存在", 404)
    meta = db.jloads(parent.get("meta"), {})
    ids = [c for c in (meta.get("children") or []) if isinstance(c, str)]
    if not ids:
        return {"task_id": tid, "children": [], "await_children": False}
    marks = ",".join("?" for _ in ids)
    rows = db.q(
        f"SELECT id, title, capability, status, agent_id, error, output, created_at FROM tasks WHERE id IN ({marks})",
        tuple(ids),
    )
    children = []
    for row in rows:
        item = dict(row)
        item["output"] = (item.get("output") or "")[:400]
        children.append(item)
    return {
        "task_id": tid,
        "await_children": bool(meta.get("await_children")),
        "child_gate": meta.get("child_gate") or "continue",
        "children": children,
    }


@route("POST", r"/api/tasks/([\w\-]+)/children")
def api_create_child_task(ctx, tid):
    body = ctx.body
    try:
        child = engine.orchestrator.create_child_task(
            tid,
            goal=str(body.get("goal") or ""),
            capability=str(body.get("capability") or ""),
            title=str(body.get("title") or ""),
            actor=str(body.get("actor") or "lead")[:40],
            executor=str(body.get("executor") or "")[:60],
        )
    except ValueError as exc:
        return ctx.error(str(exc), 400)
    except RuntimeError as exc:
        # 编排上限（深度/树规模/单父子任务数）属于业务约束，409 比 500 更贴切
        return ctx.error(str(exc), 409)
    return {"task": child}


@route("POST", r"/api/tasks/([\w\-]+)/message")
def api_task_message(ctx, tid):
    task = db.q1("SELECT id, project_id, meta, title FROM tasks WHERE id=?", (tid,))
    if not task:
        return ctx.error("任务不存在", 404)
    text = str(ctx.body.get("text") or "").strip()[:4000]
    if not text:
        return ctx.error("text 必填", 400)
    meta = db.jloads(task.get("meta"), {})
    notes = list(meta.get("notes") or [])
    notes.append({"text": text, "at": db.now(), "from": str(ctx.body.get("from") or "operator")[:40]})
    meta["notes"] = notes[-20:]
    db.x("UPDATE tasks SET meta=?, updated_at=? WHERE id=?", (db.jdumps(meta), db.now(), tid))
    bus.publish("task.message", f"给「{task['title']}」留言：{text[:60]}",
                project_id=task["project_id"], task_id=tid, actor="operator")
    return {"task_id": tid, "notes": meta["notes"]}


@route("POST", r"/api/tasks/([\w\-]+)/gate")
def api_task_gate(ctx, tid):
    gate = str(ctx.body.get("gate") or "").strip().lower()
    try:
        result = engine.orchestrator.set_child_gate(tid, gate)
    except ValueError as exc:
        return ctx.error(str(exc), 400)
    return result


@route("GET", r"/api/skills")
def api_skills(ctx):
    items = []
    for skill in skills.list_skills():
        items.append({k: skill[k] for k in ("name", "description", "capabilities", "source", "file")})
    return {"skills": items, "count": len(items)}


@route("POST", r"/api/projects/([\w\-]+)/trigger")
def api_project_trigger(ctx, pid):
    """外部事件触发项目启动：须带 X-Webhook-Token 头与已配置的 secret。

    只触发已存在项目的 launch，不接受外部改写目标/提示词 —— 防止借平台跑任意任务。
    GitHub PR webhook 的负载会被压成简短事实写进事件，供追溯。
    token 只收请求头：查询串会进浏览器历史、代理日志与 Referer（2026-12-02 评审）。
    """
    from . import webhook

    headers = getattr(ctx.handler, "headers", {}) or {}
    verified = False
    for hdr_name in ("x-webhook-token", "authorization"):
        for k, v in headers.items():
            if str(k).lower() != hdr_name:
                continue
            cand = str(v).strip()
            if cand.lower().startswith("bearer "):
                cand = cand[7:].strip()
            if webhook.verify(cand):
                verified = True
                break
        if verified:
            break
    if not verified:
        # 统一 401，不暴露"未配置"与"token 错"的区别
        return ctx.error("unauthorized", 401)
    if not db.q1("SELECT 1 AS ok FROM projects WHERE id=?", (pid,)):
        return ctx.error("项目不存在", 404)
    context = webhook.trigger_context(ctx.body or {})
    try:
        result = engine.orchestrator.launch(pid)
    except ValueError as exc:
        return ctx.error(str(exc), 404)
    except RuntimeError as exc:
        return ctx.error(str(exc), 500)
    bus.publish(
        "project.triggered", f"外部事件触发：{context.get('event', 'webhook')}",
        project_id=pid, actor="webhook",
        payload={"context": context, "result": result or {}},
    )
    return {"ok": True, "id": pid, "event": context.get("event"), "result": result or {}}


@route("GET", r"/api/webhook/status")
def api_webhook_status(ctx):
    """只返回开关状态，绝不回显 secret。"""
    from . import webhook

    # 绑定回环时 _guard_source 会拒绝非本机 Host，外部 webhook 根本到不了这里。
    # 明确提示用户必须以 --host 0.0.0.0 启动（此时来源校验让位，靠 secret 认证兜底）。
    from . import config as _cfg

    loopback = _cfg.HOST in ("127.0.0.1", "localhost", "::1")
    return {
        "enabled": webhook.enabled(), "min_secret_len": webhook.MIN_SECRET_LEN,
        "header": "X-Webhook-Token",
        "externally_reachable": not loopback,
        "hint": ("当前绑定回环地址，外部 webhook 会被来源校验拒绝；"
                 "如需接收 GitHub 请求，请用 --host 0.0.0.0 启动并确保 webhook.secret 已设置"
                 if loopback else "已绑定非回环地址，请确认由反向代理或防火墙限制来源"),
    }


@route("GET", r"/api/bridges/health")
def api_bridges_health(ctx):
    """Bridge 健康：心跳新鲜度 / 在飞 / 调用次数 / 成功率 / 最近错误。"""
    from . import bridgehealth

    return bridgehealth.collect()


@route("GET", r"/api/task-templates")
def api_task_templates(ctx):
    """预设任务模板清单（优化建议 #3）。"""
    from . import tasktemplates

    return {"templates": tasktemplates.list_templates(), "count": len(tasktemplates.list_templates())}


@route("POST", r"/api/task-templates/([\w\-]+)/apply")
def api_task_template_apply(ctx, tid):
    """把模板套到目标上，返回可直接送 POST /api/projects 的字段。"""
    from . import tasktemplates

    result = tasktemplates.apply_template(tid, ctx.body.get("targets") or "")
    if result is None:
        return ctx.error("模板不存在", 404)
    return result


@route("GET", r"/api/task-templates/([\w\-]+)")
def api_task_template_get(ctx, tid):
    """单模板全文（编辑弹窗用）。"""
    from . import tasktemplates

    t = tasktemplates.get_template(tid)
    if not t:
        return ctx.error("模板不存在", 404)
    return {"template": t}


@route("POST", r"/api/task-templates")
def api_task_template_save(ctx):
    """新增或更新自定义模板。内置模板只读，需先 clone。"""
    from . import tasktemplates

    tid, status = tasktemplates.save_template(ctx.body or {}, str(ctx.body.get("id") or ""))
    if status == "builtin_readonly":
        return ctx.error("内置模板不可直接修改，请先复制为副本", 403)
    if status == "name_and_goal_required":
        return ctx.error("名称和目标描述必填", 400)
    if status == "not_found":
        return ctx.error("模板不存在", 404)
    return {"ok": True, "id": tid}


@route("POST", r"/api/task-templates/([\w\-]+)/clone")
def api_task_template_clone(ctx, tid):
    """内置模板复制为可编辑的自定义副本。"""
    from . import tasktemplates

    new_id, status = tasktemplates.clone_template(tid)
    if status == "not_found":
        return ctx.error("模板不存在", 404)
    return {"ok": True, "id": new_id}


@route("POST", r"/api/task-templates/([\w\-]+)/delete")
def api_task_template_delete(ctx, tid):
    """删除自定义模板。内置模板不可删。"""
    from . import tasktemplates

    status = tasktemplates.delete_template(tid)
    if status == "builtin_readonly":
        return ctx.error("内置模板不可删除", 403)
    if status == "not_found":
        return ctx.error("模板不存在", 404)
    return {"ok": True}


@route("GET", r"/api/projects/([\w\-]+)/conversation")
def api_project_conversation(ctx, pid):
    """Agent 集合会话：把分配/收到/返回三类数据重组成对话流。

    返回正文来自 executions.output（之前被事件摘要吞掉的内容）。
    """
    from . import conversation

    return conversation.build(pid, limit=_limit(ctx.query, default=200))


@route("GET", r"/api/projects/([\w\-]+)/export")
def api_project_export(ctx, pid):
    """项目汇总导出：findings + 复核裁决 + 攻击图 → 一份 Markdown。

    只出 Markdown（零第三方依赖约束下不硬造 PDF）；前端用 Blob 下载。
    """
    from . import export

    try:
        md, summary = export.build_markdown(pid)
    except Exception as exc:  # noqa: BLE001 - 损坏数据/老库缺列不该让接口 500
        return ctx.error(f"汇总失败：{exc}", 500)
    if not md:
        return ctx.error("项目不存在", 404)
    return {"markdown": md, "summary": summary,
            "filename": f"{summary.get('project') or pid}-汇总报告.md"}


@route("GET", r"/api/stats/tools")
def api_stats_tools(ctx):
    """工具调用聚合：哪个工具用得最多、有多少次带明确失败信号。

    成功率 / 平均耗时在 steps 里没有可靠数据源，返回 null 并在 fields 里说明，
    不编数字。详见 backend/toolstats.py 顶部说明。
    """
    from . import toolstats

    pid = (ctx.query.get("project_id") or [""])[0].strip()
    return toolstats.aggregate(pid, limit=_limit(ctx.query, default=1000))


@route("GET", r"/api/traces/list")
def api_traces_list(ctx):
    """列出项目内跑过哪些执行。

    q= 非空时走全文检索（traces.search，支持 agent 名 / 工具名 / 中文词元），
    否则按时间倒序列出。两种模式共用 limit，前端无需切换接口。
    """
    project_id = (ctx.query.get("project_id") or [""])[0].strip()
    if not project_id:
        return ctx.error("project_id 必填", 400)
    limit = _limit(ctx.query, default=50)
    q = (ctx.query.get("q") or [""])[0].strip()
    agent_id = (ctx.query.get("agent_id") or [""])[0].strip()
    if q:
        hits = traces.search(project_id, q, agent_id=agent_id, limit=limit)
        # 检索命中带 snippet，列表视图要能显示；字段与 list_traces 对齐由前端处理。
        return {"traces": hits, "count": len(hits), "query": q, "mode": "search"}
    items = traces.list_traces(project_id, limit=limit)
    return {"traces": items, "count": len(items), "mode": "list"}


@route("GET", r"/api/traces/([\w\-]+)")
def api_traces_get(ctx, eid):
    """取某次执行的完整过程。"""
    item = traces.get_trace(eid)
    if not item:
        return ctx.error("执行记录不存在", 404)
    return item


@route("GET", r"/api/projects/([\w\-]+)/assets")
def api_project_assets(ctx, pid):
    """项目资产清单 + 覆盖统计。

    同一份资产可被多个项目复用 —— 这里只列本项目关联到的。

    顺带反查「这条资产是谁发现的」：`_settle` 会把本次抽到的资产 id 记进
    `tasks.meta.asset_ids`（最多 20 个），据此能指回任务与标题。
    界面上「资产 12 个」点开之后，用户第一个问题就是「哪个任务发现的、
    什么时候发现的」—— 没有这一列，资产库只是一堆字符串。
    """
    items = assets.list_assets(project_id=pid, limit=_limit(ctx.query, default=200))
    sources = assets.sources_by_asset(pid)
    for item in items:
        item["sources"] = sources.get(item["id"], [])
    return {
        "assets": items,
        "count": len(items),
        "coverage": assets.coverage(pid),
    }


@route("POST", r"/api/projects/([\w\-]+)/assets/backfill")
def api_project_assets_backfill(ctx, pid):
    """给已完成任务补跑资产抽取（修复「资产 0 条、发现 N 条」的历史项目）。

    幂等：assets 表按 dedup_key 去重，重复调用不会产生重复行。
    """
    if not db.q1("SELECT 1 AS ok FROM projects WHERE id=?", (pid,)):
        return ctx.error("项目不存在", 404)
    recorded = assets.backfill_project(pid)
    db.audit("operator", "assets.backfill", pid, {"recorded": recorded})
    return {"ok": True, "recorded": recorded, "assets": assets.list_assets(project_id=pid)}


@route("GET", r"/api/projects/([\w\-]+)/attack-graph")
def api_project_attack_graph(ctx, pid):
    """实时攻击流程图：目标 → 主机 → 服务 → 接口 → 发现。

    前端按 `signature` 判断是否需要重绘（结构没变就只更新状态色），
    所以这里每次都全量算一遍，不做增量 —— 数据量本来就在几百节点以内。
    """
    if not db.q1("SELECT 1 AS ok FROM projects WHERE id=?", (pid,)):
        return ctx.error("项目不存在", 404)
    return attackgraph.build(pid, limit=_limit(ctx.query, default=400))


@route("GET", r"/api/projects/([\w\-]+)/findings")
def api_project_findings(ctx, pid):
    """项目已发现的问题清单（资产之外的另一半「发现了什么」）。

    与报告用的是同一份聚合逻辑（reporter.collect_findings）：按 (标题, 详情)
    去重、保留最先发现的任务作为来源、挂平台证据引用。不在这里另写一套 ——
    两处口径一旦分叉，看板说 5 个漏洞、报告说 3 个，就没法解释了。
    """
    from .master import reporter

    items = reporter.collect_findings(pid)
    return {"findings": items, "count": len(items)}


@route("GET", r"/api/payloads")
def api_payloads(ctx):
    """已复现的 payload 经验库。只有 request/response 证据的才进得来。"""
    from . import payloads as payloads_mod

    limit = _limit(ctx.query)
    category = str((ctx.query.get("category") or [""])[0]).strip()
    items = payloads_mod.list_all(limit=limit, category=category)
    # 库里存编码原文（便于重放），界面显示解码形态；两个都给，别让前端各自实现
    for item in items:
        item["display"] = payloads_mod.display_payload(item.get("payload") or "")
    return {"payloads": items, "count": len(items)}


@route("POST", r"/api/findings/([\w\-]+)/status")
def api_finding_status(ctx, fid):
    """发现状态流转：open / verifying / verified / rejected / fixed。

    rejected 兼容旧名 false_positive。走 verify 的状态机，非法迁移会 400，
    例如「已驳回」不能直接变「已验证」（那是翻案，得先 reset 回 open）。
    """
    from . import ledger as ledger_mod

    status = str(ctx.body.get("status") or "").strip()
    note = str(ctx.body.get("note") or "").strip()
    by = str(ctx.body.get("by") or "").strip()
    try:
        ok = ledger_mod.set_status(fid, status, note, by=by)
    except ValueError as exc:
        return ctx.error(str(exc), 400)
    if not ok:
        return ctx.error("发现不存在", 404)
    db.audit("operator", "finding.status", fid, {"status": status, "note": note, "by": by})
    return {"ok": True, "id": fid, "status": status}


@route("GET", r"/api/findings/pending")
def api_findings_pending(ctx):
    """待验证队列：high/critical 全量、medium 无证据的那些，high 优先。"""
    from . import verify as verify_mod

    pid = (ctx.query.get("project_id") or [""])[0].strip()
    if not pid:
        return ctx.error("project_id 必填", 400)
    # 与全文件统一的 _limit 助手：非法值回 400 而不是 500，负值被夹到下界。
    limit = _limit(ctx.query, "limit", 50, 200)
    items = verify_mod.pending(pid, limit=limit)
    return {
        "project_id": pid,
        "items": items,
        "count": len(items),
        "stats": verify_mod.stats(pid),
    }


@route("POST", r"/api/projects/([\w\-]+)/verify-backfill")
def api_verify_backfill(ctx, pid):
    """为项目里**已有**的待验发现补派复核任务。

    存量问题：`_auto_verify_findings` 只在任务结算时触发，所以老数据（92 条
    全 open 那种）永远不会派复核，闭环对它们等于不存在。这里按来源任务分组
    重新触发一次，复用原派发逻辑的全部约束（每项目上限、同源只派一次）。
    """
    rows = db.q(
        "SELECT task_id, COUNT(*) AS n FROM findings WHERE project_id=? "
        "AND status IN ('open','verifying') GROUP BY task_id",
        (pid,),
    )
    made = 0
    for r in rows:
        tid = str(r.get("task_id") or "")
        if not tid:
            continue
        task = db.q1("SELECT * FROM tasks WHERE id=?", (tid,))
        if not task:
            continue
        found = [
            dict(f) for f in db.q(
                "SELECT * FROM findings WHERE project_id=? AND task_id=? AND status='open'",
                (pid, tid),
            )
        ]
        try:
            made += int(engine.orchestrator.auto_verify_findings(task, found, force=True) or 0)
        except Exception as exc:  # noqa: BLE001 - 单组失败不挡其它组
            db.audit("operator", "verify.backfill_error", pid, {"task": tid, "error": str(exc)[:200]})
    from . import verify as verify_mod
    db.audit("operator", "verify.backfill", pid, {"queued": made})
    return {"project_id": pid, "queued": made, "stats": verify_mod.stats(pid)}


@route("GET", r"/api/findings/verify-stats")
def api_findings_verify_stats(ctx):
    """验证覆盖度：多少已裁决、多少还悬着。报告首页与看板共用这一份口径。"""
    from . import verify as verify_mod

    pid = (ctx.query.get("project_id") or [""])[0].strip()
    if not pid:
        return ctx.error("project_id 必填", 400)
    return {"project_id": pid, "stats": verify_mod.stats(pid)}


@route("GET", r"/api/assets")
def api_assets(ctx):
    """全局资产库（跨项目）。"""
    kind = (ctx.query.get("kind") or [""])[0].strip()
    items = assets.list_assets(kind=kind, limit=_limit(ctx.query, default=200))
    return {"assets": items, "count": len(items), "coverage": assets.coverage("")}


@route("GET", r"/api/traffic")
def api_traffic(ctx):
    """流量留痕列表（摘要）。"""
    pid = (ctx.query.get("project_id") or [""])[0].strip()
    tid = (ctx.query.get("task_id") or [""])[0].strip()
    tool = (ctx.query.get("tool") or [""])[0].strip()
    items = traffic.list_traffic(pid, tid, tool, limit=_limit(ctx.query))
    return {"traffic": items, "count": len(items), "stats": traffic.stats(pid)}


@route("GET", r"/api/traffic/([\w\-]+)")
def api_traffic_detail(ctx, tfid):
    """单条流量详情：原始请求/响应（凭据头已脱敏）。"""
    item = traffic.get_traffic(tfid)
    if not item:
        return ctx.error("流量记录不存在", 404)
    return item


@route("GET", r"/api/verdicts")
def api_verdicts(ctx):
    """复核裁决记录（含指纹，可展开看实际模型输入）。"""
    pid = (ctx.query.get("project_id") or [""])[0].strip()
    items = reviewgate.list_verdicts(pid, limit=_limit(ctx.query))
    return {"verdicts": items, "count": len(items), "stats": reviewgate.stats(pid)}


@route("GET", r"/api/verdicts/([\w\-]+)")
def api_verdict_detail(ctx, vid):
    """单条裁决详情：实际模型输入 + 原文 + 指纹。"""
    item = reviewgate.get_verdict(vid)
    if not item:
        return ctx.error("裁决记录不存在", 404)
    return item


@route("GET", r"/api/projects/([\w\-]+)/todolist")
def api_todolist(ctx, pid):
    """项目推进链：每步什么状态、在等谁。"""
    view = todolist.build(pid)
    view["next_actions"] = todolist.next_actions(pid)
    return view


@route("GET", r"/api/retry-policy")
def api_retry_policy(ctx):
    """五层重试策略快照。"""
    return retry_policy.describe()



@route("GET", r"/api/projects/([\w\-]+)/dag")
def api_dag(ctx, pid):
    tasks = [_clean_task(t) for t in db.q("SELECT * FROM tasks WHERE project_id=?", (pid,))]
    edges = db.q("SELECT task_id, depends_on, relation FROM task_edges WHERE task_id IN (SELECT id FROM tasks WHERE project_id=?)", (pid,))
    deps = build_edges(edges)
    layer_map = layers([t["id"] for t in tasks], deps)
    agents = {a["id"]: a["name"] for a in registry.list_agents()}
    nodes = [
        {
            "id": t["id"],
            "title": t["title"],
            "status": t["status"],
            "capability": t.get("capability"),
            "agent": agents.get(t.get("agent_id") or "", ""),
            "layer": layer_map.get(t["id"], 0),
            "attempts": t.get("attempts", 0),
            "risk": t.get("risk"),
            "error": t.get("error", ""),
            # 多 Agent 协同的分工标记：前端画 lane 徽标用
            "lane": t.get("lane"),
            "lane_key": t.get("lane_key"),
            "lane_label": t.get("lane_label"),
            # 结构化契约：目标 / 交付物 / 验收标准
            "objective": t.get("objective") or "",
            "deliverable": t.get("deliverable") or "",
            "acceptance": t.get("acceptance") or "",
            "constraints": t.get("constraints") or [],
            # Token 用量：任务卡脚下那个数。tokens_known=False 时前端显示
            # 「未上报」而不是 0 —— 执行器没报的量不能假装是零。
            "tokens_total": t.get("tokens_total") or 0,
            "tokens_known": bool(t.get("tokens_known")),
        }
        for t in tasks
    ]
    return {"nodes": nodes, "edges": [{"from": e["depends_on"], "to": e["task_id"]} for e in edges]}


@route("GET", r"/api/projects/([\w\-]+)/events")
def api_project_events(ctx, pid):
    return {"events": bus.recent(_limit(ctx.query, default=100), project_id=pid)}


@route("GET", r"/api/tasks")
def api_tasks(ctx):
    """按状态/项目过滤任务，供协作视图与任务中心复用。

    默认返回**列表投影**（不带完整 output / output_data），并给出总数与翻页信息：
    之前一次返回 22 条就 1.7MB，其中 output+output_data 占 95%，
    而这些内容只有详情接口的弹窗才真正用得上。
    需要完整内容：``GET /api/tasks/<id>``，或临时加 ``?full=1``。
    """
    status = (ctx.query.get("status") or [None])[0]
    pid = (ctx.query.get("project_id") or [None])[0]
    limit = _limit(ctx.query)
    offset = _offset(ctx.query)
    full = str((ctx.query.get("full") or [""])[0]).lower() in ("1", "true", "yes")
    where = " WHERE 1=1"
    params: list = []
    statuses = [s.strip() for s in (status or "").split(",") if s.strip()]
    if statuses:
        where += " AND status IN (%s)" % ",".join("?" * len(statuses))
        params.extend(statuses)
    if pid:
        where += " AND project_id=?"
        params.append(pid)
    total_row = db.q1(f"SELECT COUNT(*) AS n FROM tasks{where}", params)
    total = int((total_row or {}).get("n") or 0)
    rows = db.q(
        f"SELECT * FROM tasks{where} ORDER BY updated_at DESC LIMIT ? OFFSET ?",
        [*params, limit, offset],
    )
    tasks = [_clean_task(t) for t in rows]
    agents = {a["id"]: a["name"] for a in registry.list_agents()}
    for task in tasks:
        task["agent_name"] = agents.get(task.get("agent_id") or "", "")
    if not full:
        tasks = [_slim_task(t) for t in tasks]
    return {
        "tasks": tasks,
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(tasks) < total,
    }


@route("GET", r"/api/tasks/([\w\-]+)")
def api_task(ctx, tid):
    row = db.q1("SELECT * FROM tasks WHERE id=?", (tid,))
    if not row:
        return ctx.error("任务不存在", 404)
    task = _clean_task(row)
    execs = db.q("SELECT * FROM executions WHERE task_id=? ORDER BY started_at", (tid,))
    for e in execs:
        # steps 存的是 JSON 文本（见 db.MIGRATIONS["executions"]）。
        # 不在这里解成数组的话，前端拿到的是字符串，得自己 JSON.parse ——
        # 那种活不该让每个调用方各做一遍。
        raw = e.get("steps")
        e["steps"] = db.jloads(raw, []) if raw else []
        e["meta"] = db.jloads(e.get("meta"), {}) or {}
    task["executions"] = execs
    task["depends_on"] = [r["depends_on"] for r in db.q("SELECT depends_on FROM task_edges WHERE task_id=?", (tid,))]
    # 边的语义 + 为什么还没跑
    task["edges"] = [
        {"depends_on": r["depends_on"], "relation": r.get("relation") or "depends_on"}
        for r in db.q("SELECT depends_on, relation FROM task_edges WHERE task_id=?", (tid,))
    ]
    task["blocked_reason"] = task.get("blocked_reason") or ""
    return {"task": task}


@route("DELETE", r"/api/tasks/([\w\-]+)")
def api_task_delete(ctx, tid):
    """删除单个终态任务。运行中的任务拒绝删（后台线程还握着它的 execution）。"""
    try:
        out = engine.orchestrator.delete_task(tid, actor=str(ctx.body.get("actor") or "operator")[:40])
    except ValueError as exc:
        return ctx.error(str(exc), 409)
    if not out:
        return ctx.error("任务不存在", 404)
    return {"task": out, "deleted": tid}


@route("POST", r"/api/tasks/([\w\-]+)/retry")
def api_task_retry(ctx, tid):
    task = engine.orchestrator.retry_task(tid)
    if not task:
        return ctx.error("任务不存在", 404)
    return {"task": _clean_task(task)}


@route("GET", r"/api/agents")
def api_agents(ctx):
    return {"agents": registry.list_agents()}


@route("POST", r"/api/agents/([\w\-]+)/master")
def api_set_master(ctx, aid):
    """把某个 Agent 设为主 Agent。切换是原子的：旧主 Agent 自动降级为下属。"""
    ok, reason, agent = registry.set_master(aid)
    if not ok:
        return ctx.error(reason, 404 if "不存在" in reason else 400)
    return {"master": agent, "reason": reason}


@route("DELETE", r"/api/agents/master")
def api_clear_master(ctx):
    """取消主 Agent（降级为下属）。"""
    master = registry.clear_master()
    if not master:
        return ctx.error("当前没有主 Agent", 404)
    return {"cleared": master["id"], "name": master.get("name")}


@route("GET", r"/api/agents/master")
def api_get_master(ctx):
    return {"master": registry.get_master()}


@route("POST", r"/api/agents")
def api_register_agent(ctx):
    body = ctx.body
    name = str(body.get("name") or "").strip()
    if not name:
        return ctx.error("name 必填", 400)
    try:
        max_concurrency = int(body.get("max_concurrency") or 2)
    except (TypeError, ValueError):
        return ctx.error("max_concurrency 必须是整数", 400)
    kind = str(body.get("kind") or "http").strip().lower()
    if kind not in ("native", "http", "remote", "container"):
        return ctx.error("kind 必须是 native / http / remote / container", 400)
    endpoint = str(body.get("endpoint") or "").strip()
    provider = str(body.get("provider") or "").strip().lower()
    accept = str(body.get("accept") or "read,write,exec").strip()
    strengths = str(body.get("strengths") or "").strip()
    raw_meta = body.get("meta")
    if raw_meta is not None and not isinstance(raw_meta, dict):
        return ctx.error("meta 必须是对象", 400)
    meta = dict(raw_meta or {})
    if kind == "remote":
        # 三处都可能带 provider：body.provider / endpoint=cli:// / meta.provider。
        # 谁有值用谁，绝不能拿空值盖掉别处显式传的 —— 旧数据就是只有 meta，
        # 早先这里无条件 meta.update 把 meta.provider 抹成空串，删除时找不到终端。
        if not provider and endpoint.startswith("cli://"):
            provider = endpoint.split("://", 1)[1].split("/", 1)[0].strip().lower()
        if not provider:
            provider = str(meta.get("provider") or "").strip().lower()
        if provider and provider not in catalog.SUPPORTED_PROVIDERS:
            return ctx.error(
                f"provider 必须是 {', '.join(sorted(catalog.SUPPORTED_PROVIDERS))} 之一", 400)
        # 内部调用/老测试可以先注册一个没有本地桥的 remote 镜像；
        # UI 注册一定带 provider，那条路径才会同步写 bridges.json。
        if provider and not endpoint:
            endpoint = f"cli://{provider}"
        if provider:
            meta["provider"] = provider
        meta["accept"] = accept or "read,write,exec"
        meta["strengths"] = strengths
    try:
        agent = registry.register_agent(
            name=name,
            kind=kind,
            capabilities=body.get("capabilities") or [],
            tools=body.get("tools") or [],
            endpoint=endpoint,
            max_concurrency=max_concurrency,
            status=str(body.get("status") or "online"),
            meta=meta,
        )
    except ValueError as exc:
        return ctx.error(str(exc), 400)

    terminal = {"created": False, "updated": False}
    if kind == "remote" and provider:
        # 一次操作跨 DB + bridges.json + .env 三处，没有真事务。
        # 先留桥配置原文，任何一步失败都整体回滚，否则桥重启会把残留终端
        # 重新注册成 Agent —— 用户看到的就是「删了又活」。
        snapshot = catalog.snapshot_config()
        try:
            terminal = catalog.upsert_terminal_for_worker(
                name=name, provider=provider, concurrency=max_concurrency,
                accept=accept, strengths=strengths,
            )
            cli_path = str(body.get("cli_path") or "").strip()
            if cli_path:
                key = f"RABBIT_CLI_{provider.upper()}"
                if key in api_config.FIELDS:
                    api_config.update({key: cli_path})
        except (ValueError, OSError) as exc:
            catalog.restore_config(snapshot)
            registry.unregister_agent(agent["id"])
            return ctx.error(f"本地桥配置写入失败，已回滚：{exc}", 400)
    db.audit("operator", "agent.register", agent["id"], {
        "name": name, "kind": kind, "provider": provider,
        "terminal_created": bool(terminal.get("created")),
    })
    bus.publish("agent.registered", f"新 Agent 注册：{name}", actor="operator",
                payload={"agent_id": agent["id"], "capabilities": agent["capabilities"]})
    return {
        "agent": agent, "terminal": terminal,
        "hint": ("已同步写入 bridges.json；重启桥后开始注册 Worker" if terminal.get("created")
                 else "已更新本地桥配置；重启桥后生效") if kind == "remote" else "",
    }


def _agent_provider(row: dict) -> str:
    """从 endpoint（cli://xxx）或 meta.provider 取 provider。

    endpoint 可能为空：2026-12-03 之前注册的 remote Agent 只把 provider
    写在 meta 里。删除/编辑必须同样认得这类旧数据，否则终端删不掉、
    桥重启后又把 Agent 注册回来。
    """
    ep = str(row.get("endpoint") or "")
    if ep.startswith("cli://"):
        provider = ep.split("://", 1)[1].split("/", 1)[0].strip().lower()
        if provider:
            return provider
    meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
    return str(meta.get("provider") or "").strip().lower()


@route("PATCH", r"/api/agents/([\w\-]+)")
def api_update_agent(ctx, aid):
    old = registry.get_agent(aid)
    try:
        fields = {k: v for k, v in (ctx.body or {}).items() if k != "agent_id"}
        agent = registry.update_agent(aid, **fields)
    except ValueError as exc:
        return ctx.error(str(exc), 400)
    if not agent:
        return ctx.error("Agent 不存在", 404)

    terminal_sync = {"changed": False}
    if old and (old.get("kind") == "remote" or agent.get("kind") == "remote"):
        snapshot = catalog.snapshot_config()
        try:
            old_is_remote = old.get("kind") == "remote"
            new_is_remote = agent.get("kind") == "remote"
            if old_is_remote:
                catalog.remove_terminal_by_worker(
                    str(old.get("name") or ""), f"cli://{_agent_provider(old)}"
                )
            if new_is_remote:
                provider = _agent_provider(agent)
                if provider:
                    meta = agent.get("meta") if isinstance(agent.get("meta"), dict) else {}
                    terminal_sync = {
                        "changed": True,
                        **catalog.upsert_terminal_for_worker(
                            name=str(agent.get("name") or ""),
                            provider=provider,
                            concurrency=int(agent.get("max_concurrency") or 2),
                            accept=str(meta.get("accept") or "read,write,exec"),
                            strengths=str(meta.get("strengths") or ""),
                        ),
                    }
        except (ValueError, OSError) as exc:
            # DB 已被 update_agent 改过：连同 bridges.json 一起恢复到调用前，
            # 否则界面报 400、实际 DB 已改名/换端点，刷新后又变回来了。
            catalog.restore_config(snapshot)
            restore = {k: old[k] for k in (
                "name", "kind", "endpoint", "status", "max_concurrency",
                "capabilities", "tools", "meta",
            ) if k in old}
            try:
                registry.update_agent(aid, **restore)
            except (ValueError, OSError):
                pass  # 回滚尽力而为，原始错误优先返回
            return ctx.error(f"本地桥配置同步失败，已回滚：{exc}", 400)
    bus.publish("agent.updated", f"Agent 配置更新：{agent['name']}", actor="operator",
                payload={"agent_id": aid, "status": agent["status"]})
    return {"agent": agent, "terminal_sync": terminal_sync,
            "hint": "本地桥配置已同步；重启桥后生效" if terminal_sync.get("changed") else ""}


@route("DELETE", r"/api/agents/([\w\-]+)")
def api_delete_agent(ctx, aid):
    agent = registry.get_agent(aid)
    if not agent:
        return ctx.error("Agent 不存在", 404)
    was_master = (agent.get("role") or "worker") == "master"
    if agent.get("kind") == "remote":
        # remote 行是 Worker 在 agents 表里的镜像：只删镜像的话 Worker 还在领活，
        # 但卡片没了 —— 得连 workers 表一起清，走 Worker 的删除口。
        # 镜像可能失去本体（Worker 行被单独清掉/进程异常中断留下的孤儿）：
        # 那样的行走 workers.remove 恒 404、永远删不掉 —— 回落到 registry 注销。
        if not workers.remove(aid):
            ok, reason = registry.unregister_agent(aid)
            if not ok:
                return ctx.error(reason, 409)
    else:
        ok, reason = registry.unregister_agent(aid)
        if not ok:
            return ctx.error(reason, 409)
    # 同步移除本地终端配置，否则桥看护进程会按旧 bridges.json 重启并重新注册，
    # 用户就会看到「删掉的 Agent 又显示在线」。
    terminal_removal = {"removed": False}
    if agent.get("kind") == "remote":
        try:
            # endpoint 为空的旧数据：provider 在 meta 里，重建一个 cli://
            # 传给按 (provider, name) 匹配的删除函数
            provider = _agent_provider(agent)
            endpoint = f"cli://{provider}" if provider else str(agent.get("endpoint") or "")
            terminal_removal = catalog.remove_terminal_by_worker(
                str(agent.get("name") or ""), endpoint
            )
        except OSError:
            # 配置写失败不能把已经成功的注销回滚，但要如实告诉用户
            terminal_removal = {"removed": False, "error": "bridges.json 写入失败"}
    db.audit("operator", "agent.delete", aid, {
        "name": agent["name"], "kind": agent["kind"],
        "terminal_removed": bool(terminal_removal.get("removed")),
    })
    bus.publish("agent.deleted", f"Agent 已注销：{agent['name']}", actor="operator",
                payload={"agent_id": aid, "name": agent["name"]})
    return {
        "deleted": aid,
        "name": agent["name"],
        # 删掉的正好是主 Agent 时把这件事显式回给前端，
        # 让界面立刻提示「现在没有主 Agent 了」，而不是等下一个任务卡住才发现
        "was_master": was_master,
        "master": registry.get_master(),
        "terminal_removed": bool(terminal_removal.get("removed")),
        "hint": (
            ("已删除主 Agent，当前没有主 Agent —— 汇总类任务会无处可派，"
             "请到 Agent 池重新指定一个") if was_master else
            ("已移除本地终端配置；重启桥后不再重新注册" if terminal_removal.get("removed")
             else "已注销平台记录，但本地终端配置未改动")
        ),
    }


@route("POST", r"/api/agents/health")
def api_health_all(ctx):
    return {"results": {a["id"]: supervisor.health_check(a["id"]) for a in registry.list_agents()}}


@route("POST", r"/api/agents/([\w\-]+)/health")
def api_health_one(ctx, aid):
    return supervisor.health_check(aid)


@route("POST", r"/api/agents/([\w\-]+)/scan")
def api_scan_one(ctx, aid):
    """单 Agent 本地扫描：只查 CLI 是否存在，不调模型、不发网络包。"""
    agent = registry.get_agent(aid)
    if not agent:
        return ctx.error("Agent 不存在", 404)
    provider = _agent_provider(agent)
    if not provider:
        return {"ok": False, "provider": "", "path": "",
                "hint": "这个 Agent 不是 CLI 桥接类型，没有可扫描的本地命令"}
    result = catalog.scan_provider(provider)
    db.audit("operator", "agent.scan", aid, {"provider": provider, "ok": result["ok"]})
    return result


@route("GET", r"/api/memories")
def api_memories(ctx):
    q = ctx.query
    items = memory.list_memories(
        project_id=(q.get("project_id") or [None])[0],
        kind=(q.get("kind") or [None])[0],
        status=(q.get("status") or [None])[0],
        limit=_limit(q)
    )
    return {"memories": items}


@route("POST", r"/api/memories")
def api_create_memory(ctx):
    body = ctx.body
    item = memory.capture(
        body.get("project_id"),
        str(body.get("kind") or "system"),
        str(body.get("title") or "未命名记忆"),
        str(body.get("content") or ""),
        source=body.get("source") or "manual",
        conditions=body.get("conditions") or {},
        auto_approve=bool(body.get("auto_approve", False)),
    )
    return {"memory": item}


@route("POST", r"/api/memories/([\w\-]+)/review")
def api_review_memory(ctx, mid):
    item = memory.review(mid, bool(ctx.body.get("approve")), str(ctx.body.get("by") or "operator"))
    if not item:
        return ctx.error("记忆不存在", 404)
    return {"memory": item}


@route("GET", r"/api/memories/ids")
def api_memory_ids(ctx):
    """整体全选用：返回当前筛选下所有记忆 id。

    renderMemory() 只渲染 200 条，但整体全选要覆盖列表外的记录，
    所以单独给一个只返回 id 的轻量接口，不把上千条正文拉到前端。
    """
    q = ctx.query
    kind = (q.get("kind") or [None])[0]
    status = (q.get("status") or [None])[0]
    where, args = [], []
    if kind and kind != "all":
        where.append("kind=?")
        args.append(kind)
    if status:
        where.append("status=?")
        args.append(status)
    sql = "SELECT id FROM memories"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY created_at DESC LIMIT 10000"
    ids = [r["id"] for r in db.q(sql, tuple(args))]
    return {"ids": ids, "total": len(ids)}


@route("POST", r"/api/memories/bulk-review")
def api_bulk_review_memories(ctx):
    """选中的记忆批量入库 / 批量驳回。"""
    body = ctx.body or {}
    raw = body.get("ids") or []
    if not isinstance(raw, list) or not raw:
        return ctx.error("没有选中任何记忆", 400)
    updated = memory.bulk_review(raw, bool(body.get("approve")),
                                 str(body.get("by") or "operator"))
    return {"updated": updated}


@route("POST", r"/api/memories/bulk-delete")
def api_delete_memories(ctx):
    """记忆中心多选删除：只删显式传入的 id，绝不整表清空。

    ids 由前端勾选产生，这里仍做白名单式校验（先 SELECT 出真实存在的行再删），
    避免伪造 id 或误传空列表把整张表带走。上限放宽到 10000 以支持整体全选。
    """
    raw = (ctx.body or {}).get("ids") or []
    if not isinstance(raw, list):
        return ctx.error("ids 必须是列表", 400)
    ids = [str(x) for x in raw if x][:10000]
    if not ids:
        return ctx.error("没有选中任何记忆", 400)
    marks = ",".join("?" for _ in ids)
    rows = db.q(f"SELECT id FROM memories WHERE id IN ({marks})", tuple(ids))
    found = [r["id"] for r in rows]
    if found:
        marks2 = ",".join("?" for _ in found)
        db.x(f"DELETE FROM memories WHERE id IN ({marks2})", tuple(found))
        bus.publish("memory.deleted", f"已删除 {len(found)} 条记忆",
                    actor="operator", payload={"count": len(found)})
    return {"deleted": len(found), "ids": found}


@route("GET", r"/api/approvals")
def api_approvals(ctx):
    return {"approvals": security.list_approvals(), "pending": security.pending()}


@route("POST", r"/api/approvals/([\w\-]+)/decide")
def api_decide_approval(ctx, aid):
    item = security.decide(aid, bool(ctx.body.get("approve")), str(ctx.body.get("by") or "operator"))
    if not item:
        return ctx.error("审批不存在", 404)
    return {"approval": item}


@route("GET", r"/api/audit")
def api_audit(ctx):
    limit = _limit(ctx.query, default=200)
    rows = db.q("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,))
    for row in rows:
        row["detail"] = db.jloads(row.get("detail"), {})
    return {"audit": rows}


@route("GET", r"/api/reports")
def api_reports(ctx):
    return {"reports": db.q(
        "SELECT id, project_id, title, version, created_at, archived_at, archived_by, "
        "LENGTH(body) AS size FROM reports ORDER BY created_at DESC LIMIT 100")}


# ⚠️ 必须注册在 /api/reports/([\w\-]+) **之前**：ROUTES 按顺序匹配，
# 否则 "ids" 会被当成报告 id 交给单条接口，返回 404。
@route("GET", r"/api/reports/ids")
def api_report_ids(ctx):
    """整体全选用：返回全部报告 id。

    列表接口只给 100 条，但报告可能有几百份；这里单独给一个只返回 id 的
    轻量接口，不把正文拉到前端。archived=1/0 可只看归档箱/在架。
    """
    archived = (ctx.query.get("archived") or [None])[0]
    sql = "SELECT id FROM reports"
    if archived in ("0", "1"):
        sql += " WHERE " + ("archived_at IS NOT NULL" if archived == "1" else "archived_at IS NULL")
    sql += " ORDER BY created_at DESC LIMIT 10000"
    ids = [r["id"] for r in db.q(sql)]
    return {"ids": ids, "total": len(ids)}


@route("GET", r"/api/reports/([\w\-]+)")
def api_report(ctx, rid):
    row = db.q1("SELECT * FROM reports WHERE id=?", (rid,))
    if not row:
        return ctx.error("报告不存在", 404)
    return {"report": row}


@route("POST", r"/api/reports/([\w\-]+)/regenerate")
def api_regenerate_report(ctx, rid):
    """用另一套模板重出一版报告，不覆盖旧版本（version 递增）。"""
    row = db.q1("SELECT id, project_id FROM reports WHERE id=?", (rid,))
    if not row:
        return ctx.error("报告不存在", 404)
    template = str(ctx.body.get("template") or "").strip() or None
    report = reporter.generate(row["project_id"], polish=bool(ctx.body.get("polish", False)), template=template)
    return {"report": report}


@route("POST", r"/api/reports/([\w\-]+)/archive")
def api_archive_report(ctx, rid):
    """把报告放进归档箱 / 从箱里取回。只改标记，不删正文，随时可逆。"""
    row = db.q1("SELECT id, project_id, title, archived_at FROM reports WHERE id=?", (rid,))
    if not row:
        return ctx.error("报告不存在", 404)
    archived = bool(ctx.body.get("archived", True))
    actor = str(ctx.body.get("by") or "operator")
    if archived and row["archived_at"]:
        return {"ok": True, "changed": False, "report": row}
    if not archived and not row["archived_at"]:
        return {"ok": True, "changed": False, "report": row}
    db.x(
        "UPDATE reports SET archived_at=?, archived_by=? WHERE id=?",
        (db.now() if archived else None, actor if archived else "", rid),
    )
    db.audit(actor, "report.archive" if archived else "report.restore", rid,
             {"title": row["title"], "project_id": row["project_id"]})
    bus.publish(
        "report.archived" if archived else "report.restored",
        f"{'已归档' if archived else '已取回'}：{row['title']}",
        project_id=row["project_id"], actor=actor,
        payload={"report_id": rid, "title": row["title"], "archived": archived},
    )
    fresh = db.q1("SELECT id, project_id, title, version, archived_at, archived_by FROM reports WHERE id=?", (rid,))
    return {"ok": True, "changed": True, "report": fresh}


@route("POST", r"/api/reports/bulk-archive")
def api_bulk_archive_reports(ctx):
    """批量归档 / 批量取回：一条 UPDATE + 一条汇总审计 + 一条汇总事件。"""
    body = ctx.body or {}
    raw = body.get("ids") or []
    if not isinstance(raw, list) or not raw:
        return ctx.error("没有选中任何报告", 400)
    ids = [str(x) for x in raw if x][:10000]
    marks = ",".join("?" for _ in ids)
    rows = db.q(
        f"SELECT id, archived_at FROM reports WHERE id IN ({marks})", tuple(ids)
    )
    archived = bool(body.get("archived", True))
    actor = str(body.get("by") or "operator")
    # 已经是目标状态的不重复处理，也不计入 updated
    todo = [r["id"] for r in rows
            if (archived and not r["archived_at"]) or (not archived and r["archived_at"])]
    if todo:
        marks2 = ",".join("?" for _ in todo)
        db.x(
            f"UPDATE reports SET archived_at=?, archived_by=? WHERE id IN ({marks2})",
            (db.now() if archived else None, actor if archived else "", *todo),
        )
        db.audit(actor, "report.bulk_archive" if archived else "report.bulk_restore",
                 "-", {"count": len(todo), "sample_ids": todo[:20]})
        bus.publish("report.bulk_archived" if archived else "report.bulk_restored",
                    f"批量{'归档' if archived else '取回'} {len(todo)} 份报告",
                    actor=actor, payload={"count": len(todo), "archived": archived})
    return {"updated": len(todo), "ids": todo}


@route("POST", r"/api/reports/bulk-delete")
def api_bulk_delete_reports(ctx):
    """批量删除报告：只删显式传入的 id，绝不整表清空。正文会一并删除，不可恢复。"""
    raw = (ctx.body or {}).get("ids") or []
    if not isinstance(raw, list):
        return ctx.error("ids 必须是列表", 400)
    ids = [str(x) for x in raw if x][:10000]
    if not ids:
        return ctx.error("没有选中任何报告", 400)
    marks = ",".join("?" for _ in ids)
    rows = db.q(f"SELECT id FROM reports WHERE id IN ({marks})", tuple(ids))
    found = [r["id"] for r in rows]
    if found:
        marks2 = ",".join("?" for _ in found)
        db.x(f"DELETE FROM reports WHERE id IN ({marks2})", tuple(found))
        db.audit("operator", "report.bulk_delete", "-",
                 {"count": len(found), "sample_ids": found[:20]})
        bus.publish("report.bulk_deleted", f"已删除 {len(found)} 份报告",
                    actor="operator", payload={"count": len(found)})
    return {"deleted": len(found), "ids": found}


@route("POST", r"/api/templates")
def api_template_save(ctx):
    """新建自定义报告模板（templates/<id>.md）。"""
    body = ctx.body or {}
    try:
        return templates.save_template(body.get("id"), body.get("description"), body.get("body"))
    except ValueError as exc:
        return ctx.error(str(exc), 400)


@route("DELETE", r"/api/templates/([\w\-]+)")
def api_template_delete(ctx, tid):
    """删除自定义模板；内置模板拒绝。"""
    try:
        return {"deleted": templates.delete_template(tid)}
    except ValueError as exc:
        return ctx.error(str(exc), 400)


@route("GET", r"/api/templates")
def api_templates(ctx):
    return {
        "templates": templates.list_templates(),
        "default": db.get_setting("report.default_template", "security"),
    }


@route("GET", r"/api/policy")
def api_policy(ctx):
    return policy.snapshot()


@route("PUT", r"/api/policy")
def api_update_policy(ctx):
    saved = policy.save_policy(ctx.body or {})
    bus.publish("policy.updated", "策略已更新", actor="operator", payload={"keys": list(ctx.body or {})})
    return {"policy": saved, "runtime": policy.snapshot()["runtime"]}


@route("GET", r"/api/agent-catalog")
def api_agent_catalog(ctx):
    """应用目录 + 本机 CLI 扫描 + 已接入状态（Agent 池「发现与接入」面板）。"""
    try:
        return catalog.list_all()
    except ValueError as exc:
        return ctx.error(str(exc), 400)


@route("POST", r"/api/projects/([\w\-]+)/confirm-plan")
def api_confirm_plan(ctx, pid):
    """放行待确认的方案：Paused（方案待确认）→ Running，开始派发。"""
    proj = db.q1("SELECT * FROM projects WHERE id=?", (pid,))
    if not proj:
        return ctx.error("项目不存在", 404)
    if proj["status"] != "Paused" or "待确认" not in str(proj.get("paused_reason") or ""):
        return ctx.error("该项目不在「方案待确认」状态", 400)
    db.x("UPDATE projects SET status='Running', paused_reason='', updated_at=? WHERE id=?",
         (db.now(), pid))
    bus.publish("plan.confirmed", "方案已确认，开始执行",
                project_id=pid, actor="用户", level="info")
    return {"ok": True, "status": "Running"}


@route("GET", r"/api/projects/([\w\-]+)/usage")
def api_project_usage(ctx, pid):
    """项目实时消耗：调用次数 / tokens / 金额，以及分模型明细。

    为什么单独一个接口：`llm_usage` 的账含主 Agent 规划 + 所有执行者回报，
    项目详情页要能随时看到「这单已经烧了多少」，而不是等跑完翻数据库。
    模型名为空的是桥没上报型号，金额记为 0（会低估，界面上单独标出来）。
    """
    if not db.q1("SELECT id FROM projects WHERE id=?", (pid,)):
        return ctx.error("项目不存在", 404)
    head = db.q1(
        "SELECT COUNT(*) AS calls, COALESCE(SUM(total_tokens),0) AS tokens, "
        "COALESCE(SUM(cost_usd),0) AS cost FROM llm_usage WHERE project_id=?", (pid,)) or {}
    rows = db.q("SELECT model, COUNT(*) AS calls, COALESCE(SUM(total_tokens),0) AS tokens, "
                "COALESCE(SUM(cost_usd),0) AS cost FROM llm_usage WHERE project_id=? "
                "GROUP BY model ORDER BY cost DESC", (pid,))
    return {
        "calls": int(head.get("calls") or 0),
        "tokens": int(head.get("tokens") or 0),
        "cost_usd": round(float(head.get("cost") or 0), 4),
        "by_model": [{"model": r.get("model") or "", "calls": int(r.get("calls") or 0),
                      "tokens": int(r.get("tokens") or 0),
                      "cost_usd": round(float(r.get("cost") or 0), 4)} for r in rows],
    }


@route("GET", r"/api/agent-intel")
def api_agent_intel(ctx):
    """外部能力情报：核实日期与本次花名册实际用到的公开来源。"""
    from . import agent_intel

    data = agent_intel.load()
    names = [{"name": a["name"]} for a in registry.list_agents()]
    return {
        "verified_at": data.get("verified_at"),
        "providers": sorted((data.get("profiles") or {}).keys()),
        "sources": agent_intel.sources_for(names),
    }


@route("POST", r"/api/agent-intel/refresh")
def api_agent_intel_refresh(ctx):
    """按官方链接重新抓取页面摘要；失败静默降级，不覆盖已核实的能力结论。"""
    from . import agent_intel

    return {"results": agent_intel.refresh_official()}


@route("GET", r"/api/agent-catalog/discover")
def api_agent_catalog_discover(ctx):
    """探测本机已装 Agent，返回计划但不写文件（零副作用、零网络）。"""
    from . import discovery

    return discovery.rebuild_bridges(apply=False)


@route("POST", r"/api/agent-catalog/discover")
def api_agent_catalog_discover_apply(ctx):
    """按本机实况重建 bridges.json：没装的移除，装了的填好路径，同 provider 去重。"""
    from . import discovery

    return discovery.rebuild_bridges(apply=True)


@route("POST", r"/api/agent-catalog/add")
def api_agent_catalog_add(ctx):
    """把目录项写进 bridges.json（原子替换），不代下载、不代起进程。

    同 provider 已有手工终端时默认只回 needs_confirm，避免多起一条桥抢同一 CLI；
    force 由用户在界面上明确确认后才带。
    """
    try:
        return catalog.add(str(ctx.body.get("id") or "").strip(),
                           force=bool(ctx.body.get("force")))
    except ValueError as exc:
        return ctx.error(str(exc), 400)


@route("POST", r"/api/agent-catalog/restart")
def api_agent_catalog_restart(ctx):
    """按 bridges.json 重启全部终端桥（固定脚本 + 固定参数，无用户输入进 argv）。"""
    if not _allow_remote_admin(ctx):
        return ctx.error("非本机回环连接不允许重启终端桥", 403)
    try:
        return catalog.restart_bridges(force=bool(ctx.body.get("force")))
    except ValueError as exc:
        return ctx.error(str(exc), 400)


@route("POST", r"/api/agent-catalog/remove")
def api_agent_catalog_remove(ctx):
    try:
        return catalog.remove(str(ctx.body.get("id") or "").strip())
    except ValueError as exc:
        return ctx.error(str(exc), 400)


@route("POST", r"/api/agent-catalog/generic")
def api_agent_catalog_generic(ctx):
    """用通用通道接入一个没有内置协议的 CLI。

    请求体：{id, bin?, args?, prompt_via?, output?, text_path?, cwd?, env?, accept?}
    只写配置，不起进程；重启桥才生效（与本文件其它写接口口径一致）。
    """
    try:
        # 目录外的自定义 CLI：id 为空或以 custom- 开头（且不在目录里）→ 走 add_custom_generic，
        # 由可执行文件名生成 custom-<名>。以前这里直接报「目录里没有这个 Agent」，
        # 网页端因此接不了任意本地 CLI（启动器那边已经能接，口径分裂）。
        entry_id = str(ctx.body.get("id") or "").strip()
        if not entry_id or entry_id.startswith(catalog.CUSTOM_PREFIX):
            return catalog.add_custom_generic(
                str(ctx.body.get("bin") or "").strip(), ctx.body,
                name=str(ctx.body.get("name") or "").strip(),
            )
        return catalog.add_generic(entry_id, ctx.body)
    except ValueError as exc:
        return ctx.error(str(exc), 400)


@route("POST", r"/api/agent-catalog/probe")
def api_agent_catalog_probe(ctx):
    """只读探测一个 CLI 的通用通道协议，返回配置建议（不写盘）。

    请求体：{bin: "可执行文件名或绝对路径"}
    跑 --help 与一句无害提示词，分析输出形态，给出 args / prompt_via /
    output / text_path 的建议与置信度。用户确认后才由 /generic 写入配置。
    """
    bin_path = str(ctx.body.get("bin") or "").strip()
    if not bin_path:
        return ctx.error("bin 不能为空", 400)
    # 探测会真的把用户给的任意可执行文件跑起来（--help + 一句提示词）：
    # 非回环对端不得远程触发。
    if not _allow_remote_admin(ctx):
        return ctx.error("非本机回环连接不允许探测本地 CLI", 403)
    try:
        from tools import probe_protocol
    except ImportError as exc:
        return ctx.error(f"探测模块不可用：{exc}", 500)
    try:
        return probe_protocol.probe(bin_path)
    except (OSError, ValueError) as exc:
        return ctx.error(f"探测失败：{type(exc).__name__}: {exc}", 400)


@route("POST", r"/api/projects/([\w\-]+)/steer")
def api_project_steer(ctx, pid):
    """给当前项目的主 Agent 发一条引导（main-agent 编排会话）。

    消息会变成一条预指派主 Agent 的 Ready 任务，走既有 claim/report 链路；
    回复落 tasks.output，由 GET 同路径取回。
    """
    try:
        return steer.post(
            pid,
            str(ctx.body.get("text") or ""),
            mode=str(ctx.body.get("mode") or "ask"),
        )
    except (ValueError, RuntimeError) as exc:
        return ctx.error(str(exc), 400)


@route("GET", r"/api/projects/([\w\-]+)/steer")
def api_project_steer_thread(ctx, pid):
    """主 Agent 会话消息 + 左侧会话树（主 Agent / 规划 Planner / Workers）。"""
    try:
        return steer.thread(pid, _limit(ctx.query, "limit", 50, 200))
    except ValueError as exc:
        return ctx.error(str(exc), 404)


@route("GET", r"/api/metrics/quality")
def api_metrics_quality(ctx):
    """质量基线：首次通过率 / 返工 / 成本 / 路由 / 截断 / 证据覆盖。

    `?project_id=` 可收窄到单个项目；不传就是全局。只读聚合，
    老库缺列时各段返回 0，不会让控制台 500。
    """
    return metrics.quality((ctx.query.get("project_id") or [""])[0])


@route("GET", r"/api/executions/([\w\-]+)/trace")
def api_execution_trace(ctx, execution_id):
    """一次执行的证据链：过程步骤 + 流量留痕 + 上下文压缩记录。

    报告取 evidence_refs 时从这里拿，不必自己拼两套口径。
    """
    return metrics.trace(execution_id)


@route("GET", r"/api/pricing")
def api_pricing(ctx):
    """按 DeepSeek 官方价目表重算的人民币成本（峰谷 + 缓存未命中口径）。"""
    pid = str((ctx.query.get("project_id") or [""])[0] or "").strip()
    return pricing.total_cny(pid or None)


@route("GET", r"/api/quota")
def api_quota(ctx):
    return {"quota": quota.summary()}


@route("GET", r"/api/quota/([\w\-]+)")
def api_quota_project(ctx, pid):
    return {"quota": quota.check(pid)}


@route("GET", r"/api/auth/me")
def api_auth_me(ctx):
    """单机模式：身份恒为本地 admin，没有令牌这回事。"""
    ident = ctx.identity or auth.identity()
    return {
        "auth_enabled": False,
        "mode": "local",
        "user": ident,
        "role_level": auth.ROLE_LEVEL.get(ident.get("role") or "", 0),
    }


@route("GET", r"/api/mcp/allowlist")
def api_mcp_allowlist(ctx):
    """放行给主 Agent 的工具白名单，**按 Server 分开**。

    返回结构：
      global  全局那份（未单独配的 Server 继承它）
      servers {名字: {allowlist, count, custom, source}} —— source 是本 Server 实际来自哪层
      default / practical  内置两档，供「放行实用工具」用
    顶层仍带 allowlist/count/custom（= global），老前端与测试不会因此挂掉。
    """
    glob_list, glob_src = mcp.allowlist_for("")
    payload = {
        "global": {
            "allowlist": glob_list,
            "count": len(glob_list),
            "custom": glob_src != "default",
            "source": glob_src,
        },
        "servers": {},
        "default": sorted(mcp.DEFAULT_TOOL_ALLOWLIST),
        "practical": sorted(mcp.PRACTICAL_TOOL_ALLOWLIST),
    }
    for srv in mcp.list_servers():
        name = str(srv.get("name") or "")
        if not name:
            continue
        mine, src = mcp.allowlist_for(name)
        payload["servers"][name] = {
            "allowlist": mine,
            "count": len(mine),
            "custom": src == "server",
            "source": src,
        }
    # 兼容老调用方：顶层等同全局那份
    payload.update({k: payload["global"][k] for k in ("allowlist", "count", "custom")})
    return payload


@route("GET", r"/api/mcp")
def api_mcp_list(ctx):
    return {"servers": mcp.list_servers(), "capabilities": mcp.capabilities()}


@route("POST", r"/api/mcp")
def api_mcp_add(ctx):
    name = str(ctx.body.get("name") or "").strip()
    url = str(ctx.body.get("url") or "").strip()
    command = str(ctx.body.get("command") or "").strip()
    args = ctx.body.get("args") or []
    if isinstance(args, str):
        # 三种写法都要认：换行/分号是列表式输入，空格是命令行式输入。
        # 以前只按 [\n;] 切，用户在界面上填 `--root D:/data` 会变成一个
        # 带空格的畸形参数，stdio MCP 起不来还看不出原因。
        args = ([a.strip() for a in re.split(r"[\n;]", args) if a.strip()]
                if ("\n" in args or ";" in args)
                else catalog._split_args(args))
    transport = str(ctx.body.get("transport") or "").strip()
    headers = ctx.body.get("headers")
    env = ctx.body.get("env")
    if headers is not None and not isinstance(headers, dict):
        return ctx.error("headers 必须是对象", 400)
    if env is not None and not isinstance(env, dict):
        return ctx.error("env 必须是对象", 400)
    if not name or not (url or command):
        return ctx.error("name 必填，且 url（HTTP）与 command（stdio）至少给一个", 400)
    # stdio 会起本地子进程：非回环对端不得远程让本机执行任意命令。
    stdio_like = bool(command) and str(transport or "").strip().lower() != "http"
    if stdio_like and not _allow_remote_admin(ctx):
        return ctx.error("非本机回环连接不允许登记 stdio MCP（会起本地进程）；"
                        "设置 RABBIT_ALLOW_REMOTE_ADMIN=1 可显式放行", 403)
    try:
        server = mcp.add_server(name, url, headers or {},
                                command=command, args=args, transport=transport, env=env or {})
    except mcp.McpError as exc:
        return ctx.error(str(exc), 400)
    server = mcp.refresh(server["id"])  # 登记完立刻发现工具，失败也会记录原因
    bus.publish("mcp.added", f"接入 MCP Server：{name}（{server.get('last_status')}）",
                actor="operator", payload={"server_id": server["id"], "tools": len(server.get("tools") or [])})
    return {"server": server}


@route("POST", r"/api/mcp/([\w\-]+)/refresh")
def api_mcp_refresh(ctx, mid):
    if not mcp.get_server(mid):
        return ctx.error("MCP Server 不存在", 404)
    return {"server": mcp.refresh(mid)}


@route("GET", r"/api/mcp/tools")
def api_mcp_tools(ctx):
    """按需查工具清单 / 单个工具的 inputSchema。

    为什么单独开这个口子：137 个工具的完整 schema 塞进提示词会撑爆上下文，
    但只给工具名 Agent 又不会填 arguments —— 实测它调错一次参数就放弃，
    回头继续让终端拼 curl，等于 MCP 白接。折中是「用到哪个查哪个」：
    一次 GET 几十毫秒、零 token，提示词里只要写清这个入口。
    """
    name = str((ctx.query.get("server") or [""])[0]).strip()
    tool = str((ctx.query.get("tool") or [""])[0]).strip()
    if not name:
        return ctx.error("server 必填", 400)
    srv = mcp.find_by_name(name)
    if not srv:
        return ctx.error(f"MCP 服务器 {name} 未登记或已停用", 404)
    tools = srv.get("tools") or []
    if tool:
        hit = next((t for t in tools if str(t.get("name") or "") == tool), None)
        if not hit:
            return ctx.error(f"MCP 服务器 {name} 上没有工具 {tool}", 404)
        return {
            "server": name,
            "tool": hit.get("name"),
            "description": hit.get("description") or "",
            # 参数结构就在这里：Agent 照着填 payload.arguments，不用猜
            "inputSchema": hit.get("schema") or {},
        }
    return {
        "server": name,
        "count": len(tools),
        "tools": [{"name": t.get("name"), "description": (t.get("description") or "")[:120]}
                  for t in tools],
        "hint": "加 ?tool=<工具名> 可看该工具的 inputSchema",
    }


@route("POST", r"/api/mcp/([\w\-]+)/call")
def api_mcp_call(ctx, mid):
    server = mcp.get_server(mid)
    if not server:
        return ctx.error("MCP Server 不存在", 404)
    tool = str(ctx.body.get("tool") or "").strip()
    if not tool:
        return ctx.error("tool 必填", 400)
    try:
        result = mcp.call(mcp.to_capability(server["name"], tool), ctx.body.get("arguments") or {})
    except mcp.McpError as exc:
        return ctx.error(str(exc), 400)
    return {"result": result}


def _mcp_trace_for(task_id, capability: str) -> dict:
    """把「这次 MCP 调用属于哪个任务」查出来，给 traffic 留痕用。

    只认库里真实存在的任务；查不到就返回空 dict（不记留痕，而不是记一条
    project 为空的孤儿记录 —— 那种行只会让覆盖率统计更难解释）。
    """
    tid = str(task_id or "").strip()
    if not tid:
        return {}
    row = db.q1(
        "SELECT id, project_id, current_execution_id FROM tasks WHERE id=?",
        (tid,),
    )
    if not row or not row.get("project_id"):
        return {}
    return {
        "project_id": row["project_id"],
        "task_id": row["id"],
        "execution_id": row.get("current_execution_id") or "",
        "tool": capability,
    }


@route("POST", r"/api/mcp/call")
def api_mcp_call_capability(ctx):
    """按能力名直调：`mcp:<server>:<tool>`。

    给**拉取型桥**用的。dsh / claude / pi 这些终端手里没有连远端的 MCP 客户端，
    把 `mcp:` 任务渲染成提示词丢给它们，只会换来一句「我调不了」——
    所以桥拿到这类任务时不进 CLI，直接请平台代调（零 token），再把结果按回执上报。
    用能力名而不是 server id，是因为桥只从任务的 capability 里知道名字。
    """
    cap = str(ctx.body.get("capability") or "").strip()
    if not cap.startswith(mcp.PREFIX):
        return ctx.error("capability 必须是 mcp:<server>:<tool>", 400)
    if not mcp.parse_capability(cap):
        return ctx.error("capability 格式不完整，应为 mcp:<server>:<tool>", 400)
    # 带 task_id 时把这次调用记到任务名下：拉取型终端的 Burp 操作全走这条代调通路，
    # 不归因的话 traffic_log 对它们永远是空的，报告里的证据覆盖率也就没有意义。
    # execution_id 由平台自己查 —— 桥只认任务 id，不该由它维护执行编号。
    trace = _mcp_trace_for(ctx.body.get("task_id"), cap)
    if trace:
        traffic.set_context(**trace)
    try:
        result = mcp.call(cap, ctx.body.get("arguments") or {})
    except mcp.McpError as exc:
        return ctx.error(str(exc), 400)
    finally:
        if trace:
            traffic.clear_context()
    return {"result": result, "traced": bool(trace)}


@route("PATCH", r"/api/mcp/([\w\-]+)")
def api_mcp_toggle(ctx, mid):
    server = mcp.set_enabled(mid, bool(ctx.body.get("enabled", True)))
    if not server:
        return ctx.error("MCP Server 不存在", 404)
    return {"server": server}


@route("DELETE", r"/api/mcp/([\w\-]+)")
def api_mcp_delete(ctx, mid):
    if not mcp.remove_server(mid):
        return ctx.error("MCP Server 不存在", 404)
    bus.publish("mcp.removed", "已移除 MCP Server", actor="operator", payload={"server_id": mid})
    return {"ok": True}


# -------- 分布式 Worker（拉取模式） --------

@route("GET", r"/api/workers")
def api_workers(ctx):
    return workers.summary()


@route("POST", r"/api/workers")
def api_worker_register(ctx):
    """登记拉取型 Worker。

    2026-11-12 起不再接收 capabilities / affinity / skills：平台不给 Agent
    打能力标签，分工由主 Agent 分析任务并研判各 Agent 能力后分配决定。
    老桥若仍带这些字段，服务端直接忽略，行为不受影响。
    """
    name = str(ctx.body.get("name") or "").strip()
    try:
        max_concurrency = int(ctx.body.get("max_concurrency") or 2)
    except (TypeError, ValueError):
        return ctx.error("max_concurrency 必须是整数", 400)
    try:
        worker = workers.register(
            name=name,
            endpoint=str(ctx.body.get("endpoint") or ""),
            max_concurrency=max(1, min(64, max_concurrency)),
            accept=ctx.body.get("accept") or "",
            strengths=str(ctx.body.get("strengths") or ""),
        )
    except ValueError as exc:
        return ctx.error(str(exc), 400)
    return {"worker": worker}


@route("DELETE", r"/api/workers/([\w\-]+)")
def api_worker_remove(ctx, wid):
    if not workers.remove(wid):
        return ctx.error("Worker 不存在", 404)
    return {"ok": True}


@route("POST", r"/api/workers/([\w\-]+)/heartbeat")
def api_worker_heartbeat(ctx, wid):
    inflight_ids = ctx.body.get("inflight_ids")
    if inflight_ids is not None and not (
        isinstance(inflight_ids, list) and all(isinstance(x, str) for x in inflight_ids)
    ):
        return ctx.error("inflight_ids 必须是字符串数组", 400)
    worker = workers.heartbeat(
        wid,
        ctx.body.get("inflight"),
        ctx.body.get("max_concurrency"),
        accept=ctx.body.get("accept"),
        strengths=ctx.body.get("strengths"),
        inflight_ids=inflight_ids,
    )
    if not worker:
        return ctx.error("Worker 未注册", 404)
    return {"worker": worker}


@route("POST", r"/api/workers/([\w\-]+)/claim")
def api_worker_claim(ctx, wid):
    try:
        job = workers.claim(wid)
    except ValueError as exc:
        return ctx.error(str(exc), 404)
    return {"job": job}


@route("POST", r"/api/workers/([\w\-]+)/report")
def api_worker_report(ctx, wid):
    task_id = str(ctx.body.get("task_id") or "")
    execution_id = str(ctx.body.get("execution_id") or "")
    if not task_id or not execution_id:
        return ctx.error("task_id 与 execution_id 必填", 400)
    try:
        outcome = workers.report(wid, task_id, execution_id, ctx.body.get("result") or {})
    except ValueError as exc:
        return ctx.error(str(exc), 400)
    return {"outcome": outcome}


# 在设置页展示、但不该原样回传的配置项
# 在设置页展示、但不该原样回传的配置项。
# 平台内置模型（master.llm.providers）已随「规划归主 Agent」移除，不再需要脱敏；
# api_key 保留在名单里，是因为历史库里可能还留着值 —— 脱敏逻辑本身仍是需要的。
SECRET_KEYS = ("master.llm.api_key", "webhook.secret")


def mask_secret(value: str) -> str:
    """留头尾几位、中间盖住。空值仍返回空串，前端据此判断「没配」。"""
    value = (value or "").strip()
    if not value:
        return ""
    if len(value) <= 8:
        return "•" * len(value)
    return f"{value[:3]}……{value[-4:]}"


def settings_for_client() -> dict:
    """给前端的设置快照：密钥类只出掩码。GET / PUT 都必须走这里，别漏一处。"""
    settings = db.get_settings()
    for key in list(settings):
        if str(key).strip() in SECRET_KEYS and settings.get(key):
            # 按 strip 后的键名判断：历史库或手工写库可能留下 "master.llm.api_key " 变体
            settings[key] = mask_secret(settings[key])
    return settings


@route("GET", r"/api/settings")
def api_settings(ctx):
    """设置页要区分两个「master」，别混成一个。

    - `master`：平台内部的规划器 / 审查器 / 报告器（Rabbit Master），
      它是一个**模块**，不是 Agent 池里的实体，也不占 Agent 席位。
      平台已不内置规划模型，拆解由 master_agent 完成。
    - `master_agent`：用户在 Agent 池里指定的那个主 Agent，
      承接汇总与最终输出（`agents.role='master'`）。

    早期设置页只有前者，界面上「主 Agent」显示成 "Rabbit Master" ——
    用户设了 dsh 却看到这个名字，会以为自己指定的没生效。
    """
    master_agent = registry.get_master()
    return {
        "settings": settings_for_client(),
        "master": master.snapshot(),
        "master_agent": master_agent,
    }


@route("GET", r"/api/api-config")
def api_get_api_config(ctx):
    """Agent 池 API 配置：密钥只回掩码，不回明文。"""
    return api_config.snapshot()


@route("POST", r"/api/api-config")
def api_update_api_config(ctx):
    values = ctx.body.get("values") or {}
    remove = ctx.body.get("remove") or []
    if not isinstance(values, dict) or not isinstance(remove, list):
        return ctx.error("values 必须是对象，remove 必须是数组", 400)
    try:
        snap = api_config.update(values, remove)
    except ValueError as exc:
        return ctx.error(str(exc), 400)
    # 审计只记键名，绝不记值；/api/audit 可直接查，写明文等于掩码白做。
    db.audit("operator", "api_config.update", "", {
        "updated": sorted(str(k) for k in values),
        "removed": sorted(str(k) for k in remove),
    })
    return snap


@route("POST", r"/api/settings/secret")
def api_reveal_secret(ctx):
    """显式"看一眼"某个密钥。单机模式没有令牌门禁，所以这里只做白名单 + 审计留痕。"""
    key = str(ctx.body.get("key") or "").strip()
    if key not in SECRET_KEYS:
        return ctx.error("该配置项不支持查看", 400)
    if not _allow_remote_admin(ctx):
        return ctx.error("非本机回环连接不允许查看密钥（设置 RABBIT_ALLOW_REMOTE_ADMIN=1 可显式放行）", 403)
    value = db.get_setting(key, "") or ""
    db.audit("operator", "settings.reveal", key, {"configured": bool(value)})
    # 刻意不发 SSE：查看只是一个读动作，推事件会让设置页整块重绘、把输入框重置掉
    return {"key": key, "value": value}


@route("PUT", r"/api/settings")
def api_update_settings(ctx):
    # 键名先规范化：`"master.llm.api_key "`（尾随空格）这种变体不能被当成另一个键存下来，
    # 否则掩码/审计脱敏都按精确键名匹配，密钥会以明文回显。
    normalized: dict[str, str] = {}
    for raw_key, value in (ctx.body or {}).items():
        key = str(raw_key).strip()
        if not key:
            continue
        if key in config.DEFAULT_SETTINGS or key.startswith(
            ("master.", "orchestrator.", "security.", "memory.", "ui.", "quota.", "report.",
             "runtime.", "roe.", "mcp.", "loop.")
        ):
            # 前端拿到的密钥是掩码，原样提交回来等于把它覆盖成 "abc……wxyz"
            if key in SECRET_KEYS and str(value or "").strip() == mask_secret(db.get_setting(key, "")):
                continue
            text = "" if value is None else str(value)
            if key == "roe.default_template":
                # 和 projects.roe 的 PUT 上限保持一致，别让一段超长文本进上下文
                text = text[:20000]
            normalized[key] = text
            db.set_setting(key, text)
    # 审计 detail 里绝不能落密钥明文：/api/audit 是可直接查询的，
    # 把 api_key 抄一份进去等于让"掩码"白做。
    db.audit("operator", "settings.update", "", _redact_settings(normalized))
    bus.publish("settings.updated", "系统配置已更新", actor="operator", payload={"keys": list(normalized)})
    return {"settings": settings_for_client()}


@route("GET", r"/api/settings/roe")
def api_roe_template(ctx):
    """交战规则默认模板的配置快照。

    内置模板原文一并返回：设置页要展示「内置模板长什么样」，前端再抄一份
    必然和 engine 漂移，所以只认后端这一份。
    """
    stored = str(db.get_setting("roe.default_template", "") or "")
    return {
        "template": stored,
        "builtin": engine.BUILTIN_ROE_TEMPLATE,
        "placeholders": list(engine.ROE_PLACEHOLDERS),
        "sample_targets": ["example.com", "10.0.0.0/24"],
        "customized": bool(stored.strip()),
    }


@route("POST", r"/api/settings/roe/preview")
def api_roe_preview(ctx):
    """渲染预览。设置页预览和项目弹窗「套用默认模板」都调这里 ——
    占位符替换只在 engine.render_roe_template 一份，前后端不会各写一套。

    template 留空表示「用内置模板」，和 roe.default_template 存空串同义。
    """
    body = ctx.body or {}
    targets = body.get("targets") or []
    if isinstance(targets, str):
        targets = [t.strip() for t in re.split(r"[,\n;]", targets) if t.strip()]
    if not isinstance(targets, list):
        return ctx.error("targets 必须是数组或字符串", 400)
    tpl = str(body.get("template") or "")
    using_builtin = not tpl.strip()
    effective = engine.BUILTIN_ROE_TEMPLATE if using_builtin else tpl[:20000]
    return {
        "roe": engine.render_roe_template(
            effective, [str(t) for t in targets],
            name=str(body.get("name") or ""), goal=str(body.get("goal") or ""),
        ),
        "using_builtin": using_builtin,
    }


@route("GET", r"/api/master")
def api_master(ctx):
    return {"master": master.snapshot()}


@route("GET", r"/api/events")
def api_events(ctx):
    limit = _limit(ctx.query, default=120)
    pid = (ctx.query.get("project_id") or [None])[0]
    return {"events": bus.recent(limit, project_id=pid)}


@route("GET", r"/api/demo/bootstrap")
def api_demo_bootstrap(ctx):
    """返回本机可用的演示目标：RabbitAgents 自己。"""
    return {
        "targets": [f"http://127.0.0.1:{config.PORT}"],
        "goal": f"对 {config.PORT} 端口的 RabbitAgents 控制台做一次授权的安全评估：指纹识别、安全响应头审计、暴露面端口扫描、敏感路径探测，最后给出风险评估与报告",
        "name": "RabbitAgents 自检评估",
    }


# -------- HTTP 层 --------

class Context:
    def __init__(self, handler: "ApiHandler", match: re.Match, query: dict, body: dict):
        self.handler = handler
        self.match = match
        self.query = query
        self.body = body or {}

    @property
    def identity(self) -> dict | None:
        return getattr(self.handler, "identity", None)

    def args(self) -> list:
        return list(self.match.groups())

    def error(self, message: str, status: int = 400):
        self.handler.send_json({"error": message}, status)
        return None


class ApiHandler(BaseHTTPRequestHandler):
    # 不往 Server 头里写版本号与运行时版本：那是免费的指纹情报。
    server_version = "RabbitAgents"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    # keep-alive 下空转连接会一直占着一个线程（ThreadingHTTPServer 一线程一连接）。
    # 30s 内没新请求就断开：浏览器会自己重连，服务端不会积出几十条死线程。
    # SSE 是例外 —— stream_events 里会把 socket 超时改回 None。
    timeout = 30

    def version_string(self) -> str:
        return self.server_version

    # ---- 基础设施 ----
    def log_message(self, fmt, *args):  # 静默访问日志
        return

    def finish(self) -> None:
        """请求线程收尾：先把线程局部的 SQLite 连接关掉再退出。

    以前只靠 atexit 扫，进程内新建的每条请求线程都会把连接拖到退出时才关；
    keep-alive 加上超时断开后，线程数会明显变多，句柄跟着涨。
    """
        try:
            super().finish()
        finally:
            db.close_thread_conn()

    def _common_headers(self) -> None:
        """所有响应统一的硬化头。SSE / 静态资源 / JSON 都走这里，避免漏一处。"""
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        # 前端只有外部 app.js/style.css；style 里用到了一次性内联变量，故放行 inline style。
        # 不写 HSTS：当前是纯 HTTP 回环，启用 TLS 后再加。
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; "
            "frame-ancestors 'none'; form-action 'none'",
        )

    def send_json(self, payload, status: int = 200) -> None:
        raw = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self._common_headers()
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _read_chunked(self) -> bytes:
        """解码 Transfer-Encoding: chunked 的请求体（HTTP/1.1 分块传输）。

        BaseHTTPRequestHandler 不代劳：没写 Content-Length 的 POST 以前会被
        read_body 直接当空体（前端大请求偶发丢 body）。这里按 RFC 7230 §7.1
        最小实现：块大小行（十六进制）→ 数据 → CRLF，末块 0；尊重 MAX_BODY。
        """
        total = 0
        parts: list[bytes] = []
        while True:
            line = self.rfile.readline(2048)
            if not line:
                raise BadRequest("chunked 请求体意外截断")
            size_field = line.split(b";", 1)[0].strip()
            try:
                size = int(size_field, 16)
            except ValueError:
                raise BadRequest("chunk 大小必须是十六进制整数")
            if size < 0:
                raise BadRequest("chunk 大小不能为负数")
            if size == 0:
                # 末块后可能有 trailer 行读到空行为止
                while True:
                    trailer = self.rfile.readline(2048)
                    if trailer in (b"\r\n", b"\n", b""):
                        break
                return b"".join(parts)
            total += size
            if total > MAX_BODY:
                raise BadRequest(f"请求体超过上限（{MAX_BODY} 字节）")
            parts.append(self.rfile.read(size))
            crlf = self.rfile.read(2)
            if crlf not in (b"\r\n", b"\n"):
                raise BadRequest("chunk 结束缺少 CRLF")

    def read_body(self) -> dict:
        """读取并解析 JSON 请求体。

        边界都要挡住，因为这是最容易被一个坏客户端拖垮的地方：
        Content-Length 非数字、负数、超大、非 JSON 类型、body 不是 JSON 对象；
        chunked 分块体同样过 MAX_BODY 与 Content-Type 校验（2026-12-02 优化）。
        """
        raw_len = (self.headers.get("Content-Length") or "").strip()
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if raw_len:
            try:
                length = int(raw_len)
            except ValueError:
                raise BadRequest("Content-Length 必须是整数")
            if length < 0:
                raise BadRequest("Content-Length 不能为负数")
            if length > MAX_BODY:
                raise BadRequest(f"请求体超过上限（{MAX_BODY} 字节）")
            if length == 0:
                return {}
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            # 只接受 JSON：跨站「简单请求」只能发 text/plain / form-urlencoded，
            # 挡住它们等于关掉了不需要预检的 CSRF 通道。没写 Content-Type 的
            # 本机脚本（curl / urllib）放行，避免把正常自动化挡在门外。
            if ctype and not (ctype == "application/json" or ctype.endswith("+json")):
                raise BadRequest("Content-Type 必须是 application/json")
            raw = self.rfile.read(length)
        elif "chunked" in te:
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype and not (ctype == "application/json" or ctype.endswith("+json")):
                raise BadRequest("Content-Type 必须是 application/json")
            raw = self._read_chunked()
        else:
            return {}
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except json.JSONDecodeError:
            raise BadRequest("请求体不是合法 JSON")
        return data if isinstance(data, dict) else {"_": data}

    def _consume_unexpected_body(self, method: str) -> None:
        """GET/DELETE 理论上没有 body，但客户端可能带。

        HTTP/1.1 是长连接：不把声明的字节读掉，下一段 body 会被当成新的
        请求行解析 —— 表现为一个 TCP 请求收到两个响应（请求走私的土壤）。
        chunked 体的字节同样要读干净（2026-12-02 优化）。
        """
        if method in ("POST", "PUT", "PATCH"):
            return
        raw_len = (self.headers.get("Content-Length") or "").strip()
        if not raw_len and "chunked" not in (self.headers.get("Transfer-Encoding") or "").lower():
            return
        try:
            length = int(raw_len) if raw_len else 0
        except ValueError:
            raise BadRequest("Content-Length 必须是整数")
        if length < 0:
            raise BadRequest("Content-Length 不能为负数")
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            self._read_chunked()
            return
        if length == 0:
            return
        if length > MAX_BODY:
            raise BadRequest(f"请求体超过上限（{MAX_BODY} 字节）")
        self.rfile.read(length)

    def _drain_body(self, deadline: float = 0.3) -> None:
        """拒绝请求后把剩余体读掉，再让连接关闭。

        为什么需要：HTTP/1.1 下服务端提前返回错误后直接 close，若请求体还有
        没读的字节，内核发的是 RST 而不是 FIN —— 客户端可能还没读到响应就先抛
        ConnectionResetError。`test_chunked_oversized_rejected` 偶发失败就是这个：
        客户端在发 4MB，服务端读到 chunk 头就报超限并关连接。

        读掉剩余字节能让 close 变成正常挥手，客户端能稳定拿到 400。
        限时（默认 0.3s）限量（最多 64×64KB），避免被超大 body 拖住。
        """
        try:
            self.connection.settimeout(deadline)
        except OSError:
            return
        try:
            for _ in range(64):
                if not self.rfile.read(65536):
                    break
        except (OSError, ValueError):
            pass
        finally:
            try:
                self.connection.settimeout(None)
            except OSError:
                pass

    def _local_origins(self) -> set[str]:
        hosts = {"127.0.0.1", "localhost", "::1", config.HOST}
        origins: set[str] = set()
        for host in hosts:
            for scheme in ("http", "https"):
                if ":" in host:  # IPv6 字面量
                    origins.add(f"{scheme}://[{host}]:{config.PORT}")
                else:
                    origins.add(f"{scheme}://{host}:{config.PORT}")
        return origins

    def _guard_source(self, method: str) -> None:
        """来源校验：挡 DNS rebinding 与跨站写操作。

        只在绑定回环地址时生效 —— 一旦用户显式 `--host 0.0.0.0` 对外提供服务，
        来源本来就不可枚举（应由反向代理负责），这里过度拦截反而会挡住正常访问。
        """
        if config.HOST not in ("127.0.0.1", "localhost", "::1"):
            return
        host = (self.headers.get("Host") or "").strip()
        if not host:
            raise Forbidden("缺少 Host 头：只接受本机回环地址访问")
        try:
            hostname = urlsplit("//" + host).hostname or ""
        except ValueError:
            raise Forbidden("Host 头格式非法")
        if hostname not in ("127.0.0.1", "localhost", "::1"):
            raise Forbidden("Host 不被允许：只接受本机回环地址访问")
        origin = (self.headers.get("Origin") or "").strip()
        if origin and origin not in self._local_origins():
            raise Forbidden("跨站请求被拒绝：Origin 不在本机白名单内")

    def _authorize(self, method: str, path: str) -> bool:
        """单机模式：不验令牌，任何请求都是本地 admin。

        以前这里是 Bearer / ?token= 双通道 + 角色门禁；按用户要求整套令牌门禁已退役，
        需要多人隔离时应该走「授权范围 + 策略 + 审批」，而不是发一串 rb_ 开头的口令。
        """
        self.identity = auth.identity()
        return True

    def dispatch(self, method: str) -> None:
        try:
            self._guard_source(method)
        except BadRequest as exc:
            self.close_connection = True
            self.send_json({"error": str(exc)}, exc.status)
            self._drain_body()
            return

        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = parse_qs(parsed.query)

        if path == "/api/events/stream":
            if method != "GET":
                self.close_connection = True
                self.send_json({"error": "method not allowed"}, 405)
                return
            self.stream_events(query)
            return

        if path.startswith("/api/") and not self._authorize(method, path):
            return

        try:
            # 先把不该有 body 的方法可能带来的字节读掉，避免长连接串包
            self._consume_unexpected_body(method)
            body = self.read_body() if method in ("POST", "PUT", "PATCH") else {}
        except BadRequest as exc:
            # 出错时关连接：body 没读完就继续复用，会被当成下一个请求解析
            self.close_connection = True
            self.send_json({"error": str(exc)}, exc.status)
            # 先把没读完的请求体读掉再关：直接 close 会让内核发 RST，
            # 客户端可能还没收到 400 就报 ConnectionResetError。
            self._drain_body()
            return
        for route_method, pattern, func_name in ROUTES:
            if route_method != method:
                continue
            match = pattern.match(path)
            if not match:
                continue
            handler_fn = globals()[func_name]
            ctx = Context(self, match, query, body)
            try:
                result = handler_fn(ctx, *match.groups())
                if result is not None:
                    self.send_json(result)
            except (ConnectionError, TimeoutError):
                # 客户端在响应写完之前就断开了（关标签页、SSE 取消、网络抖动）。
                # 这**不是**服务端错误，但以前它掉进下面的 `except Exception`：
                # 先 traceback.print_exc() 打一整页假栈，再试一次 send_json(500) ——
                # 对端早没了，那一次必然又抛，最后被 handle_error 吞掉。
                # 日志里于是每次关页面都留一行 Traceback，排查真问题时全是噪音。
                # 这里直接收摊：不打印、不再写。
                self.close_connection = True
                return
            except BadRequest as exc:
                self.send_json({"error": str(exc)}, exc.status)
            except Exception as exc:  # noqa: BLE001
                # 细节只进服务端日志：把异常类型/路径回给客户端等于免费送内部结构。
                traceback.print_exc()
                self.send_json({"error": "服务器内部错误（详情见服务端日志）"}, 500)
            return

        if method == "GET":
            self.serve_static(path)
        else:
            self.send_json({"error": "not found"}, 404)

    # ---- 静态资源 ----
    def serve_static(self, path: str) -> None:
        if path in ("/", ""):
            path = "/index.html"
        try:
            target = (config.FRONTEND_DIR / path.lstrip("/")).resolve()
            target.relative_to(config.FRONTEND_DIR.resolve())
        except (ValueError, OSError):
            # 越界（.. / 绝对路径 / 盘符）与非法路径一律拒绝，不区分 403/404 细节
            self.send_json({"error": "forbidden"}, 403)
            return
        if not target.is_file():
            # 前端使用 hash 路由，深链始终命中 "/"，因此这里不做 index.html 兜底：
            # 未命中文件就老实返回 404，避免 /.env、/admin 之类的探测被误判为存在。
            self.send_json({"error": "not found"}, 404)
            return
        try:
            raw = target.read_bytes()
        except OSError:
            self.send_json({"error": "not found"}, 404)
            return
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-cache")
        self._common_headers()
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # ---- SSE ----
    def stream_events(self, query: dict) -> None:
        queue = None
        try:
            # SSE 是长连接：不要被 ApiHandler.timeout=30 掐断。
            try:
                self.connection.settimeout(None)
            except OSError:
                pass
            project_id = (query.get("project_id") or [None])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Transfer-Encoding", "chunked")
            self._common_headers()
            self.end_headers()
            self.close_connection = False

            def push(payload: dict) -> None:
                # 带上 id:，浏览器断线重连时会回传 Last-Event-ID，历史回放才能补缺口
                eid = payload.get("id")
                prefix = f"id: {eid}\n" if eid else ""
                data = f"{prefix}data: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n".encode("utf-8")
                self.wfile.write(f"{len(data):X}\r\n".encode("ascii") + data + b"\r\n")
                self.wfile.flush()

            def ping() -> None:
                # 必须是一条**命名事件**：以前写注释块 `: ping`，那对 EventSource
                # 根本不是事件，前端永远收不到心跳 → StreamState.lastEventAt
                # 一直是旧值，20s 后被判成「SSE 断了」，又开回轮询。
                # 块长度必须等于数据长度（声明错会让浏览器判
                # ERR_INVALID_CHUNKED_ENCODING 并每 15s 重连）。
                chunk = b"event: ping\ndata: {}\n\n"
                self.wfile.write(f"{len(chunk):X}\r\n".encode("ascii") + chunk + b"\r\n")
                self.wfile.flush()

            queue = bus.subscribe()
            # 先订阅再回放历史，历史与实时之间不会丢事件；但两边可能重叠，
            # 用 last_id 去重，避免前端把同一条事件渲染两次。
            # 断线续传锚点：浏览器 EventSource 自动重连会带 Last-Event-ID；
            # 但代码里 `es.close()` 后再 `new EventSource()` 不会带这个头 ——
            # 前端另外把最后看到的 id 放在 ?after_id 里传回来。
            raw_last = (self.headers.get("Last-Event-ID") or "").strip()
            if not raw_last:
                raw_last = str((query.get("after_id") or [""])[0] or "").strip()
            try:
                after_id = int(raw_last or 0)
            except ValueError:
                after_id = 0
            if raw_last and after_id > 0:
                # 断线重连：**把所有缺口补齐**，不能只补固定条数 —— 早期这里写
                # recent(30)，断线期间产生 50 条时最早 20 条被静默丢弃，前端时间线
                # 出现看不见的空洞。replay() 会分页追平；触顶则显式告知被截断。
                history, truncated = bus.replay(after_id, project_id=project_id)
            else:
                # 首次打开页面：只回放最近一段，不是整个历史。
                # 老库可能积累上万条，全量回放会让首屏卡住、也没人看那么早的。
                history = bus.recent(30, project_id=project_id, after_id=0)
                truncated = False
            last_id = after_id
            push({"type": "stream.open", "ts": db.now(), "message": "事件流已连接", "payload": {}})
            if truncated:
                # 明确告知「历史太长，没全给你」，而不是假装完整 ——
                # 用户至少知道需要手动刷新看全量。
                # 注意：这两条控制事件**不带 id**。带了 id:0 会让浏览器把
                # Last-Event-ID 重置成 0，下次重连又要求全量回放 —— 自掘坟墓。
                push({
                    "type": "stream.truncated", "ts": db.now(),
                    "message": f"断线期间事件过多，已跳过部分历史（从 id {after_id} 起补了 {len(history)} 条）",
                    "payload": {"after_id": after_id, "replayed": len(history)},
                })
            for event in history:
                last_id = max(last_id, int(event.get("id") or 0))
                push(event)
            while True:
                try:
                    event = queue.get(timeout=15)
                except Exception:  # queue.Empty 心跳，保持连接与代理存活
                    ping()
                    continue
                if project_id and event.get("project_id") not in (project_id, None):
                    continue
                eid = int(event.get("id") or 0)
                if eid and eid <= last_id:
                    continue
                last_id = max(last_id, eid)
                push(event)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            # 订阅必须在 finally 里回收：客户端在 open/历史回放阶段就断开时，
            # 这里如果漏了，队列会一直留在总线里，越积越多。
            if queue is not None:
                bus.unsubscribe(queue)
            try:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    # ---- 动词 ----
    def do_GET(self):  # noqa: N802
        self.dispatch("GET")

    def do_POST(self):  # noqa: N802
        self.dispatch("POST")

    def do_PUT(self):  # noqa: N802
        self.dispatch("PUT")

    def do_PATCH(self):  # noqa: N802
        self.dispatch("PATCH")

    def do_DELETE(self):  # noqa: N802
        self.dispatch("DELETE")


class RabbitServer(ThreadingHTTPServer):
    daemon_threads = True
    # Windows 的 SO_REUSEADDR 语义接近 SO_REUSEPORT：允许多个进程同时 LISTEN
    # 同一个 8000。反复双击启动器会起出好几个平台实例，请求随机落到
    # 旧进程上（表现为「代码明明改了、接口还是 404」），而且多份调度器共用
    # 一个 SQLite，任务可能被重复派发。关掉它，第二个实例 bind 直接抛
    # WSAEADDRINUSE，run.py 捕获 OSError 后给出「端口被占用」的明确提示。
    # Linux/macOS 保留 SO_REUSEADDR，避免重启时卡在 TIME_WAIT。
    allow_reuse_address = os.name != "nt"

    def handle_error(self, request, client_address) -> None:
        """客户端主动断开（关标签页、SSE 取消）不是服务端错误，不必刷栈。"""
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def serve() -> RabbitServer:
    engine.bootstrap()
    engine.reset_running_state()
    server = RabbitServer((config.HOST, config.PORT), ApiHandler)
    bus.publish("system.ready", f"RabbitAgents 已启动：http://{config.HOST}:{config.PORT}", actor="system")
    return server
