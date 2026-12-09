"""SQLite 数据层：建表、连接管理与通用查询封装。

零依赖，单文件数据库。每个线程持有独立连接（sqlite3 对象不可跨线程共享），
写操作通过全局锁串行化，避免多线程调度下的 database is locked。
"""
from __future__ import annotations

import atexit
import json
import os
import sqlite3
import threading
import time
import uuid
import weakref
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterable, Iterator

from . import config

_local = threading.local()
_write_lock = threading.RLock()

class _RabbitConnection(sqlite3.Connection):
    """线程局部连接的兜底清理：对象被 GC 时自己 close，不把警告甩到退出阶段。

    sqlite3.Connection 本身不支持 weakref，但子类支持；__del__ 不调用基类的
    __del__，所以不会触发 `ResourceWarning: unclosed database`。
    """

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:  # 退出路径不抛错
            pass


# 弱引用集合只用于 atexit 兜底；不延迟 GC（强引用会把清理全挤到退出阶段，
# 实测那时线程局部槽已清，atexit 反而捞不到）。平时靠上面的 __del__ 收口。
_connections = weakref.WeakSet()
_connections_lock = threading.Lock()


def _close_all_connections() -> None:
    """进程退出时关闭仍存活的连接。可重复调用，异常吞掉。"""
    try:
        with _connections_lock:
            conns = list(_connections)
        for c in conns:
            try:
                c.close()
            except sqlite3.Error:
                pass
    except Exception:  # atexit 阶段模块可能已在拆，别把退出码带歪
        pass


atexit.register(_close_all_connections)


def now() -> str:
    """统一时间戳：本地时区 ISO8601（毫秒）。"""
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def jloads(raw: Any, default: Any = None) -> Any:
    if raw is None or raw == "":
        return default if default is not None else {}
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        # 损坏的 JSON 静默回 default 会让元数据问题永远不可见（写坏没人知道，
        # 读坏全变空 dict）。记一条 warn，至少留个排查线索。
        try:
            import logging

            logging.getLogger("rabbit.db").warning(
                "JSON 字段解析失败，按空值处理：%.120r", raw)
        except Exception:  # noqa: BLE001 - 告警本身绝不能影响主流程
            pass
        return default if default is not None else {}


def jdumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    goal TEXT NOT NULL,
    targets TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'Draft',
    mode TEXT NOT NULL DEFAULT 'heuristic',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    parent_id TEXT,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    task_type TEXT NOT NULL DEFAULT 'generic',
    capability TEXT NOT NULL DEFAULT 'generic',
    status TEXT NOT NULL DEFAULT 'Draft',
    agent_id TEXT,
    priority INTEGER NOT NULL DEFAULT 5,
    risk TEXT NOT NULL DEFAULT 'passive',
    payload TEXT NOT NULL DEFAULT '{}',
    output TEXT NOT NULL DEFAULT '',
    output_data TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    meta TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_id);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
-- 「某 Agent 名下还有多少在飞任务」：注销 Agent / 重建指标都按 (agent_id, status) 查，
-- 没索引就是全表扫。
CREATE INDEX IF NOT EXISTS idx_tasks_agent_status ON tasks(agent_id, status);

CREATE TABLE IF NOT EXISTS task_edges (
    task_id TEXT NOT NULL,
    depends_on TEXT NOT NULL,
    relation TEXT NOT NULL DEFAULT 'depends_on',
    PRIMARY KEY (task_id, depends_on)
);
-- 反向查「谁依赖我」：解锁下游任务 / 级联失败都要按 depends_on 找边。
CREATE INDEX IF NOT EXISTS idx_edges_depends ON task_edges(depends_on);

-- 资产真值库：全局共享，跨项目复用。
-- dedup_key 由程序计算（kind:value），Agent 只提交原始信息。
CREATE TABLE IF NOT EXISTS assets (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    value TEXT NOT NULL,
    dedup_key TEXT NOT NULL UNIQUE,
    parent_id TEXT NOT NULL DEFAULT '',
    meta TEXT NOT NULL DEFAULT '{}',
    first_seen_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_assets_kind ON assets(kind);
CREATE INDEX IF NOT EXISTS idx_assets_parent ON assets(parent_id);

-- 项目 ↔ 资产关联。同一资产可被多个项目引用（这正是「跨项目复用」的落点）。
CREATE TABLE IF NOT EXISTS project_assets (
    project_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    PRIMARY KEY (project_id, asset_id)
);
CREATE INDEX IF NOT EXISTS idx_pa_asset ON project_assets(asset_id);

-- 流量留痕：原始请求/响应，供事后复核。
-- 凭据类头的值已脱敏 —— 留痕是为了复核，不是为了保存凭据。
CREATE TABLE IF NOT EXISTS traffic_log (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT '',
    task_id TEXT NOT NULL DEFAULT '',
    execution_id TEXT NOT NULL DEFAULT '',
    tool TEXT NOT NULL DEFAULT '',
    method TEXT NOT NULL DEFAULT 'GET',
    url TEXT NOT NULL DEFAULT '',
    request_headers TEXT NOT NULL DEFAULT '{}',
    request_body TEXT NOT NULL DEFAULT '',
    status INTEGER NOT NULL DEFAULT 0,
    response_headers TEXT NOT NULL DEFAULT '{}',
    response_body TEXT NOT NULL DEFAULT '',
    latency_ms INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_traffic_project ON traffic_log(project_id, id);
CREATE INDEX IF NOT EXISTS idx_traffic_task ON traffic_log(task_id);

CREATE TABLE IF NOT EXISTS executions (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'Running',
    started_at TEXT NOT NULL,
    finished_at TEXT,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    output TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    meta TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_exec_task ON executions(task_id);
-- 实时计数（agents.running / 并发容量）按 (status, agent_id) 过滤；
-- 项目详情按 (project_id, started_at) 取「每个任务最近一次执行」。
CREATE INDEX IF NOT EXISTS idx_exec_status ON executions(status, agent_id);
CREATE INDEX IF NOT EXISTS idx_exec_project ON executions(project_id, started_at);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    type TEXT NOT NULL,
    project_id TEXT,
    task_id TEXT,
    actor TEXT NOT NULL DEFAULT 'system',
    level TEXT NOT NULL DEFAULT 'info',
    message TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT '{}',
    idem TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_project ON events(project_id, id);

CREATE TABLE IF NOT EXISTS agents (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'native',
    endpoint TEXT NOT NULL DEFAULT '',
    capabilities TEXT NOT NULL DEFAULT '[]',
    tools TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'online',
    max_concurrency INTEGER NOT NULL DEFAULT 2,
    registered_at TEXT NOT NULL,
    last_health_at TEXT,
    meta TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS agent_metrics (
    agent_id TEXT PRIMARY KEY,
    total INTEGER NOT NULL DEFAULT 0,
    success INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    total_latency_ms INTEGER NOT NULL DEFAULT 0,
    avg_latency_ms INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    project_id TEXT,
    kind TEXT NOT NULL DEFAULT 'experience',
    title TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    conditions TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    hits INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    reviewed_at TEXT,
    expires_at TEXT
);
-- 经验检索与过期清扫都按 (status, created_at) 走。
CREATE INDEX IF NOT EXISTS idx_memories_status_created ON memories(status, created_at);

CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    project_id TEXT,
    task_id TEXT,
    action TEXT NOT NULL,
    risk TEXT NOT NULL DEFAULT 'active',
    reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    requested_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by TEXT
);
-- 调度每轮都要问「这个任务有没有已批准的审批」，按 (project_id, task_id, status) 查。
CREATE INDEX IF NOT EXISTS idx_approvals_proj_task ON approvals(project_id, task_id, status);

-- 复核门留痕：
-- 每次裁决都存**实际送给模型的输入**与 SHA-256 指纹，事后可展开核对。
-- 自动放行也要留痕 —— 否则无法解释「为什么这次没拦」。
CREATE TABLE IF NOT EXISTS verdict_log (
    id TEXT PRIMARY KEY,
    project_id TEXT,
    task_id TEXT,
    action TEXT NOT NULL DEFAULT '',
    agent_id TEXT NOT NULL DEFAULT '',
    agent_name TEXT NOT NULL DEFAULT '',
    decision TEXT NOT NULL DEFAULT 'deny',
    comment TEXT NOT NULL DEFAULT '',
    input_sha256 TEXT NOT NULL DEFAULT '',
    input_text TEXT NOT NULL DEFAULT '',
    raw_output TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_verdict_project ON verdict_log(project_id, id);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '{}',
    level TEXT NOT NULL DEFAULT 'info'
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(id);

CREATE TABLE IF NOT EXISTS reports (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS findings (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT '',
    task_id TEXT NOT NULL DEFAULT '',
    execution_id TEXT NOT NULL DEFAULT '',
    agent_id TEXT NOT NULL DEFAULT '',
    -- 归一化后的标题（去空白/标点），同一问题在不同任务里被不同措辞复述时归并用
    dedup_key TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    severity TEXT NOT NULL DEFAULT 'info',
    confidence TEXT NOT NULL DEFAULT 'suspected',
    detail TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL DEFAULT '',
    endpoint TEXT NOT NULL DEFAULT '',
    -- 原始证据：request/response/raw/poc/command，缺这个就不能冒充「已复现」
    evidence TEXT NOT NULL DEFAULT '{}',
    source TEXT NOT NULL DEFAULT '',
    -- 验证闭环：status 走 open → verifying → verified / rejected。
    -- confidence 是「发现者自报」的置信度，verdict 是「他人复现后」的裁决，
    -- 两者不可混用 —— 自报 confirmed 不等于验证通过（2026-12-02 补）。
    status TEXT NOT NULL DEFAULT 'open',
    verdict TEXT NOT NULL DEFAULT '',
    verdict_by TEXT NOT NULL DEFAULT '',
    verdict_at TEXT NOT NULL DEFAULT '',
    verdict_note TEXT NOT NULL DEFAULT '',
    verify_task_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_findings_project ON findings(project_id, severity);
CREATE UNIQUE INDEX IF NOT EXISTS idx_findings_dedup ON findings(project_id, dedup_key);
CREATE INDEX IF NOT EXISTS idx_findings_task ON findings(task_id);
CREATE INDEX IF NOT EXISTS idx_findings_status ON findings(project_id, status);

CREATE TABLE IF NOT EXISTS payloads (
    id TEXT PRIMARY KEY,
    -- 目标特征：WAF / 框架 / 参数位置等，命中时按特征注入规划提示词
    signature TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT '',
    technique TEXT NOT NULL DEFAULT '',
    condition TEXT NOT NULL DEFAULT '',
    severity TEXT NOT NULL DEFAULT 'info',
    project_id TEXT NOT NULL DEFAULT '',
    task_id TEXT NOT NULL DEFAULT '',
    -- 只有拿得出 request/response 的「已复现」经验才进库，疑似的不污染弹药库
    evidence TEXT NOT NULL DEFAULT '{}',
    hits INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_payloads_sig ON payloads(signature);
CREATE INDEX IF NOT EXISTS idx_payloads_cat ON payloads(category);

CREATE TABLE IF NOT EXISTS plan_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    dag TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    project_id TEXT,
    purpose TEXT NOT NULL DEFAULT 'plan',
    model TEXT NOT NULL DEFAULT '',
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_usage_project ON llm_usage(project_id);

CREATE TABLE IF NOT EXISTS mcp_servers (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    url TEXT NOT NULL,
    headers TEXT NOT NULL DEFAULT '{}',
    enabled INTEGER NOT NULL DEFAULT 1,
    tools TEXT NOT NULL DEFAULT '[]',
    last_status TEXT NOT NULL DEFAULT '',
    last_checked_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workers (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    endpoint TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'pull',
    status TEXT NOT NULL DEFAULT 'offline',
    last_heartbeat TEXT,
    inflight INTEGER NOT NULL DEFAULT 0,
    capabilities TEXT NOT NULL DEFAULT '[]',
    meta TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
"""


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(
        config.DB_PATH, timeout=30, isolation_level=None, factory=_RabbitConnection
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    # foreign_keys=ON 目前是前瞻性开关：SCHEMA 里没有 FOREIGN KEY 约束，
    # pragma 此刻空转；补外键约束时它才会真正生效。保留它是为了将来加约束时
    # 不用再想起来（SQLite 默认关闭外键，忘了开会静默失效）。
    conn.execute("PRAGMA foreign_keys=ON")
    with _connections_lock:
        _connections.add(conn)
    return conn


def conn() -> sqlite3.Connection:
    c = getattr(_local, "conn", None)
    if c is None:
        c = _connect()
        _local.conn = c
    return c


def close_thread_conn() -> None:
    """关闭当前线程持有的连接（供短生命期工作线程收尾调用）。

    HTTP 请求线程在 keep-alive 下活得比一个请求久得多：不主动关，每次
    新建线程都会多一条 SQLite 句柄，直到进程退出才被 atexit 扫到。
    只关**本线程**的连接 —— sqlite3 连接不能跨线程关闭。
    """
    c = getattr(_local, "conn", None)
    if c is None:
        return
    _local.conn = None
    try:
        c.close()
    except sqlite3.Error:
        pass


# schema 版本（2026-12-03 优化）：user_version 记录库已演进到哪一步。
#   1 = 初始 SCHEMA（executescript，IF NOT EXISTS 幂等）
#   2 = MIGRATIONS 补列 + 唯一索引（idem / task_id 等）
#   3 = mcp_servers.env（stdio 显式环境变量）
#   4 = 热路径索引（executions/tasks/approvals/memories/task_edges）
# 演进规则：新增列/索引 → 在 MIGRATIONS 或 _migrate 里加步骤 + 抬版本号；
# 已应用的库只跑增量（ver < SCHEMA_VERSION 才进 _migrate）。
SCHEMA_VERSION = 4

MIGRATIONS = {
    "approvals": {"expires_at": "TEXT", "policy_snapshot": "TEXT NOT NULL DEFAULT '{}'"},
    "projects": {
        "template": "TEXT NOT NULL DEFAULT 'security'",
        "paused_reason": "TEXT NOT NULL DEFAULT ''",
        # 渗透项目的交战规则（ROE）与 per-engagement 凭据：
        # ROE 会在每次派发时强制注入任务上下文；凭据只注入本项目的非元任务。
        "roe": "TEXT NOT NULL DEFAULT ''",
        "credentials": "TEXT NOT NULL DEFAULT '{}'",
        # 本项目勾选启用的 MCP Server 名数组（如 ["burp"]）。
        # 规划时把这些 Server 下的工具列给主 Agent；按 Server 勾选而不是逐工具挑，
        # 137 个工具逐个选对用户是折磨。
        "mcp_servers": "TEXT NOT NULL DEFAULT '[]'",
    },
    # executions 是后加的表，老库可能没有 worker_id（区分「谁来领的」）。
    # steps 是 Agent 工作流详情视图的数据源：存**精简后的步骤序列**（JSON 数组），
    # 不是 CLI 原始输出 —— claude 的 stream-json 一次能吐几十上百条事件、
    # 工具输出动辄几百 KB，原样入库会把库撑大且前端渲染不动。这里只留
    # 「阶段 / 工具调用 / 工具结果 / 正文 / 收尾」五类（见 tools/bridge_agent.py: summarize_steps）。
    # 老库升级后该列为 NULL，前端按「该终端不提供过程事件」降级显示。
    # ⚠️ 同一个表的列必须写在一个 dict 里 —— 拆成两个同名键会被后者静默覆盖。
    "executions": {
        "worker_id": "TEXT NOT NULL DEFAULT ''",
        "steps": "TEXT",
        # 二期：Agent 实际收到的 prompt 原文（桥层脱敏后随回报送上来的 meta.prompt_sent）。
        # 集合会话的「收到」气泡优先显示它，没有则回退结构化契约（老执行/老桥）。
        # NULL = 老数据或该终端不上报 prompt，不是「agent 没收到任务」。
        "prompt": "TEXT",
        # 任务租约（claim lease）：拉取 Worker 领走任务时写入到期时间，
        # 执行期间由心跳续约；超期未续约即视为 Worker 已死，Supervisor 回收任务。
        # NULL = 没有租约（native / push / 老数据），按原有 120s 超时逻辑处理。
        "lease_until": "TEXT",
        # Token 用量（见 backend/usage.py 的归一规则）。
        # 三个数分开存而不是只留总数：「输入 8k、输出 200」和「输入 4k、输出 4.2k」
        # 总额一样，但前者是检索型、后者是生成型 —— 排查成本时得看得见这个区别。
        # 全 0 表示**这次执行没有上报用量**（老桥 / 不报用量的 CLI），不是没花钱。
        "tokens_prompt": "INTEGER NOT NULL DEFAULT 0",
        "tokens_completion": "INTEGER NOT NULL DEFAULT 0",
        "tokens_cache": "INTEGER NOT NULL DEFAULT 0",
        # 总额单独存：缓存到底算不算在输入里，各家口径不同（见 backend/usage.py），
        # 存下来就不用每次显示时再推一遍口径 —— 那正是算错的地方。
        "tokens_total": "INTEGER NOT NULL DEFAULT 0",
    },
    # 报告归档：archived_at 为空表示在架，非空即入箱（拖拽归档用，不删数据）
    # template：报告用的是哪套模板（security / vuln / executive / evidence）。
    # 没有这一列时弹窗下拉只能停在第一项，重出会把「漏洞报告」按「完整版」重做一遍。
    "reports": {"archived_at": "TEXT", "archived_by": "TEXT NOT NULL DEFAULT ''",
                "template": "TEXT NOT NULL DEFAULT ''"},
    # MCP 支持 stdio 传输：url 为空时用 command + args 起子进程，env 显式注入环境
    "mcp_servers": {"transport": "TEXT NOT NULL DEFAULT 'http'",
                    "command": "TEXT NOT NULL DEFAULT ''",
                    "args": "TEXT NOT NULL DEFAULT '[]'",
                    "env": "TEXT NOT NULL DEFAULT '{}'"},
    # 任务的结构化描述。原先只有 description 一段自由文本，导致「目标是什么、
    # 交付什么、什么算做完」全靠从文字里猜 —— 主 Agent 拆解时说不清，
    # 子 Agent 执行时也只能猜。这里把四要素拆成独立列。
    "tasks": {
        # objective：这个子任务要达成什么（区别于 description 的做法说明）
        "objective": "TEXT NOT NULL DEFAULT ''",
        # constraints：执行约束（授权范围、不可越界项），JSON 数组
        "constraints": "TEXT NOT NULL DEFAULT '[]'",
        # deliverable：交付物形态（报告/结论/代码/数据），验收时按它核对
        "deliverable": "TEXT NOT NULL DEFAULT ''",
        # acceptance：验收标准，完成判据
        "acceptance": "TEXT NOT NULL DEFAULT ''",
        # current_execution_id：当前「有效」的那次执行。
        # 迟到回报 / 超时旧执行 / 人工重排队都必须靠它做代际校验，
        # 否则旧 execution 的回报会把新 attempt 的任务写成 Completed。
        "current_execution_id": "TEXT NOT NULL DEFAULT ''",
        # 运行时编排：
        # parent_task 记录「我是哪个 lead 任务动态派生的」，形成任务树；
        # 编排上限（深度/树规模/单父子任务数）按这条链计算。
        "parent_task": "TEXT NOT NULL DEFAULT ''",
        # blocked_reason：为什么这个任务还没跑。
        # ，
        # 否则任务卡在 Blocked 时用户只能猜。
        #
        # ⚠️ 必须写在这个 dict 里，不能另起一个同名 "tasks" 键 ——
        # 重复键会被后者静默覆盖，先前那个 dict 的列（objective 等）
        # 就全都不会被迁移，新库直接缺列。
        "blocked_reason": "TEXT NOT NULL DEFAULT ''",
        # 任务累计 token 用量（跨多次尝试累加，由 engine._record_usage 写）。
        # tokens_reported 记「有几次尝试真的报了用量」：没有它就无法区分
        # 「这个任务只花了 0」和「执行器没报、我们不知道」—— 界面上前者显示
        # 0，后者必须显示「未上报」，否则等于编数字。
        "tokens_prompt": "INTEGER NOT NULL DEFAULT 0",
        "tokens_completion": "INTEGER NOT NULL DEFAULT 0",
        "tokens_cache": "INTEGER NOT NULL DEFAULT 0",
        "tokens_total": "INTEGER NOT NULL DEFAULT 0",
        "tokens_reported": "INTEGER NOT NULL DEFAULT 0",
    },
    # Agent 的角色。
    # role='master' 表示「主 Agent」：承接汇总/输出这类元任务；
    # role='worker' 表示「下属 Agent」：承接具体的执行任务。
    # parent_id 记录下属归属哪个主 Agent —— 主 Agent 切换后，旧下属不会
    # 被新主 Agent 误用（见 registry.candidates 的归属过滤）。
    "agents": {
        "role": "TEXT NOT NULL DEFAULT 'worker'",
        "parent_id": "TEXT NOT NULL DEFAULT ''",
    },
    # events 的幂等键：Worker 重复上报 / 恢复流程重放时避免同一条落两次
    "events": {"idem": "TEXT"},
    # task_edges.relation：边的**语义**，不只是「谁依赖谁」。
    # 
    # 只有依赖边时，看板只能回答「谁排在谁前面」，答不出「为什么测这个」。
    #   depends_on    前置必须先完成（默认，保持旧行为）
    #   derived_from  本任务由该任务派生（前者是后者的来源）
    #   yields        该任务产出喂给了本任务
    "task_edges": {"relation": "TEXT NOT NULL DEFAULT 'depends_on'"},
    # llm_usage 早先只记「平台自己调模型」的账（project_id + purpose），
    # 而真正烧 token 的是外部 CLI。执行器回报的用量现在也记进这张表，
    # 靠 task_id 才能回答「这个任务花了多少」以及「同一任务重试几次共花多少」。
    "llm_usage": {"task_id": "TEXT NOT NULL DEFAULT ''", "total_tokens": "INTEGER NOT NULL DEFAULT 0"},
}


def _migrate(conn_: sqlite3.Connection) -> None:
    """轻量迁移：只补列，不重建表。老库可直接升级。"""
    for table, columns in MIGRATIONS.items():
        existing = {row[1] for row in conn_.execute(f"PRAGMA table_info({table})").fetchall()}
        for column, ddl in columns.items():
            if column not in existing:
                conn_.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
    # 幂等键唯一索引：部分索引（只约束非 NULL），老数据里 idem 为 NULL 的行不受影响。
    # 有了它，「查一下有没有 → 再插」的竞态也被数据库兜住（并发重复上报时只成一条）。
    try:
        conn_.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_events_idem ON events(idem) WHERE idem IS NOT NULL"
        )
    except sqlite3.Error:
        # 历史库里若已存在重复 idem（理论上不该有），不阻断启动 —— 降级为代码层去重
        pass
    # 按任务查用量：任务卡/任务弹窗每次刷新都要查，没索引就得全表扫。
    # 必须放在 ALTER 之后 —— 老库上 llm_usage 还没有 task_id 列，先建索引会直接报错。
    try:
        conn_.execute("CREATE INDEX IF NOT EXISTS idx_usage_task ON llm_usage(task_id)")
    except sqlite3.Error:
        pass
    # v4 热路径索引：老库已经建过表，SCHEMA 里的 CREATE INDEX 只在首次
    # init_db 时随 executescript 跑到；升级路径必须在这里补一遍。
    for ddl in (
        "CREATE INDEX IF NOT EXISTS idx_exec_status ON executions(status, agent_id)",
        "CREATE INDEX IF NOT EXISTS idx_exec_project ON executions(project_id, started_at)",
        "CREATE INDEX IF NOT EXISTS idx_tasks_agent_status ON tasks(agent_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_approvals_proj_task ON approvals(project_id, task_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_memories_status_created ON memories(status, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_edges_depends ON task_edges(depends_on)",
    ):
        try:
            conn_.execute(ddl)
        except sqlite3.Error:
            pass
    _ensure_single_master(conn_)


def _ensure_single_master(conn_: sqlite3.Connection) -> None:
    """保证「最多一个主 Agent」，并在启动时修复历史数据。

    为什么要用唯一索引而不是只靠代码保证：主 Agent 是全局单例，
    两个 master 同时存在会让路由出现不确定行为（同一个汇总任务派给谁？）。
    代码层切换已经做了原子降级，这里再加一道数据库约束兜底。

    修复策略：有多个 master 时只留**最早注册**的那个，其余降级为 worker
    —— 注册顺序是唯一稳定且可解释的判据，比"留任意一个"更容易向用户交代。
    """
    try:
        dupes = conn_.execute(
            "SELECT id FROM agents WHERE role='master' ORDER BY registered_at ASC, id ASC"
        ).fetchall()
        if len(dupes) > 1:
            keep = dupes[0][0]
            for row in dupes[1:]:
                conn_.execute("UPDATE agents SET role='worker' WHERE id=?", (row[0],))
            conn_.execute("UPDATE agents SET role='master' WHERE id=?", (keep,))
        conn_.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_agents_single_master "
            "ON agents(role) WHERE role='master'"
        )
    except sqlite3.Error:
        # 索引建不起来（例如历史数据异常）不该让平台起不来：
        # 路由层还有 registry.set_master 的原子降级兜底。
        pass


# 已退役的配置键：老库里可能还留着值，启动时清掉，避免"这开关到底还生不生效"的误判
LEGACY_SETTINGS = ("auth.enabled",)


def init_db() -> None:
    c = conn()
    with _write_lock:
        c.executescript(SCHEMA)
        # 版本化迁移（2026-12-03 优化）：user_version 记录已应用的版本，
        # 以后每次 schema 演进 = 新增一个版本步骤 + 抬 SCHEMA_VERSION，
        # 不再「每次启动全量重放 ALTER」——老库只补缺列，且能回答
        # 「这个库演进到哪一步了」（降级/备份/调试都有锚点）。
        ver = int(c.execute("PRAGMA user_version").fetchone()[0] or 0)
        if ver < SCHEMA_VERSION:
            _migrate(c)
            c.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        elif ver > SCHEMA_VERSION:
            # 库比代码新（降级场景）：列都在，SCHEMA 的 IF NOT EXISTS 不会删列，
            # 功能可能缺 —— 明确警告而不是静默半残。
            print(f"[db] 警告：数据库版本 {ver} 高于当前代码 {SCHEMA_VERSION}，"
                  f"可能存在未适配的 schema")
        for key in LEGACY_SETTINGS:
            c.execute("DELETE FROM settings WHERE key=?", (key,))
        # users 表随令牌门禁一起退役：留着只是一堆没人能验证的 token 哈希
        c.execute("DROP TABLE IF EXISTS users")
        _purge_legacy_native(c)
        # 默认配置项落库（幂等）。这段一度被误缩进到 _purge_legacy_native 的
        # except 分支里，而那个函数在没有 ag_native 时会提前 return —— 于是 settings
        # 表永远是空的，只能靠 get_setting 的内存默认值兜着；一旦某个键被写坏，
        # 连"改回默认值"都做不到。
        for key, value in config.DEFAULT_SETTINGS.items():
            c.execute(
                "INSERT INTO settings(key, value, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO NOTHING",
                (key, value, now()),
            )
        _relax_legacy_limits(c)
        _zero_limit_migration(c)


def _zero_limit_migration(c: sqlite3.Connection) -> None:
    """一次性把老库里存着的「限制性默认值」清掉（2026-11-10）。

    为什么必须有这一步：`init_db()` 播种默认值用的是 `ON CONFLICT DO NOTHING`。
    老库的 settings 里存着 `security.require_approval_out_of_scope=true`、
    `runtime.vuln_probe.max_requests=60`、`project_max_parallel=3` 这些旧值 ——
    只改 config.py 的默认值，用户重启后读到的还是库里那行，等于「代码零限制、
    实际还在拦」。实测 2026-11-10 的真实库就是这个状态。

    只改**等于旧默认值**的条目，用户显式设过的其它值不动；marker 保证只跑一次，
    以后想手动收紧也不会被悄悄改回去。
    """
    row = c.execute("SELECT value FROM settings WHERE key='schema.zero_limits_v1'").fetchone()
    if row and str(row["value"] or "") == "1":
        return
    now_s = now()
    pairs = (
        ("security.require_approval_out_of_scope", ("true",), "false"),
        ("runtime.vuln_probe.max_requests", ("60", "2000"), "0"),
        ("runtime.port_scan.max_ports", ("1024", "65535"), "0"),
        ("runtime.path_discover.max_paths", ("100", "20000"), "0"),
        ("orchestrator.project_max_parallel", ("3", "8"),
         config.DEFAULT_SETTINGS["orchestrator.project_max_parallel"]),
    )
    for key, olds, new in pairs:
        for old in olds:
            c.execute(
                "UPDATE settings SET value=?, updated_at=? WHERE key=? AND value=?",
                (new, now_s, key, old),
            )
    c.execute(
        "INSERT OR REPLACE INTO settings(key, value, updated_at) VALUES(?,?,?)",
        ("schema.zero_limits_v1", "1", now_s),
    )


def _relax_legacy_limits(c: sqlite3.Connection) -> None:
    """一次性把老库里的「保守默认值」放宽（2026-11-09）。

    背景：`orchestrator.task_timeout` 曾经默认 120 秒、后来 600 秒，两个值都被写进了
    老库的 settings 表。用户从来没改过它，但 get_setting 会优先读库里那行 ——
    于是新默认值永远不生效，正常渗透任务（全端口扫描、逐参数验证）一到点就被判超时。

    只改**等于旧默认值**的条目，用户显式设过的其它值一律不动；用 marker 保证只跑一次，
    避免以后用户手动设成 120 又被悄悄改掉。
    """
    row = c.execute("SELECT value FROM settings WHERE key='schema.caps_relaxed'").fetchone()
    version = str((row["value"] if row else "") or "")
    if version == "2":
        return
    now_s = now()
    for old in ("120", "600"):
        c.execute(
            "UPDATE settings SET value=?, updated_at=? "
            "WHERE key='orchestrator.task_timeout' AND value=?",
            (str(config.TASK_TIMEOUT), now_s, old),
        )
    # 并发默认值也一起放宽（旧默认 3 / 4 个槽位）。
    c.execute(
        "UPDATE settings SET value=?, updated_at=? "
        "WHERE key='orchestrator.project_max_parallel' AND value='3'",
        (config.DEFAULT_SETTINGS["orchestrator.project_max_parallel"], now_s),
    )
    c.execute(
        "UPDATE settings SET value=?, updated_at=? "
        "WHERE key='orchestrator.max_workers' AND value='4'",
        (config.DEFAULT_SETTINGS["orchestrator.max_workers"], now_s),
    )
    c.execute(
        "INSERT OR REPLACE INTO settings(key, value, updated_at) VALUES(?,?,?)",
        ("schema.caps_relaxed", "2", now_s),
    )


def _purge_legacy_native(conn_: sqlite3.Connection) -> None:
    """清掉老库里的内置 Native Agent。

    平台不再自带任何执行器：Agent 全部由用户添加。老库升级上来时
    ag_native 还在，留着会有两个问题：
      1. 用户以为自己没配 Agent 也能跑，实际是平台自带的在干活；
      2. 它占着 report_writing 能力，会跟用户指定的主 Agent 抢汇总任务。
    所以升级时一并删掉，并把指向它的任务解开引用。
    """
    try:
        row = conn_.execute("SELECT id FROM agents WHERE id='ag_native'").fetchone()
        if not row:
            return
        conn_.execute("UPDATE tasks SET agent_id=NULL WHERE agent_id='ag_native'")
        conn_.execute("DELETE FROM agent_metrics WHERE agent_id='ag_native'")
        conn_.execute("DELETE FROM agents WHERE id='ag_native'")
    except sqlite3.Error:
        # 删不掉不该让平台起不来：路由层已经不认识它（capabilities 匹配不到就派不出去）
        pass


def q(sql: str, params: Iterable[Any] = ()) -> list[dict]:
    cur = conn().execute(sql, tuple(params))
    return [dict(row) for row in cur.fetchall()]


def q1(sql: str, params: Iterable[Any] = ()) -> dict | None:
    rows = q(sql, params)
    return rows[0] if rows else None


def x(sql: str, params: Iterable[Any] = ()) -> int:
    with _write_lock:
        cur = conn().execute(sql, tuple(params))
        return cur.rowcount


def insert(sql: str, params: Iterable[Any] = ()) -> int:
    with _write_lock:
        cur = conn().execute(sql, tuple(params))
        return int(cur.lastrowid or 0)


@contextmanager
def tx() -> Iterator[sqlite3.Connection]:
    c = conn()
    with _write_lock:
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
        except Exception:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise
        else:
            c.execute("COMMIT")


# -------- settings --------

def get_setting(key: str, default: str | None = None) -> str:
    row = q1("SELECT value FROM settings WHERE key=?", (key,))
    if row:
        return row["value"]
    if default is not None:
        return default
    return config.DEFAULT_SETTINGS.get(key, "")


def get_settings() -> dict[str, str]:
    merged = dict(config.DEFAULT_SETTINGS)
    for row in q("SELECT key, value FROM settings"):
        merged[row["key"]] = row["value"]
    return merged


def set_setting(key: str, value: str) -> None:
    x(
        "INSERT INTO settings(key, value, updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, value, now()),
    )


def setting_bool(key: str, default: bool = False) -> bool:
    return str(get_setting(key, "true" if default else "false")).lower() in ("1", "true", "yes", "on")


def setting_int(key: str, default: int = 0) -> int:
    try:
        return int(float(get_setting(key, str(default))))
    except (TypeError, ValueError):
        return default


# -------- 行对象解析 --------

def parse_task(row: dict | None) -> dict | None:
    """把任务行的 JSON 字符串字段解析成对象，供业务层直接使用。"""
    if not row:
        return None
    task = dict(row)
    task["payload"] = jloads(task.get("payload"), {})
    task["meta"] = jloads(task.get("meta"), {})
    task["output_data"] = jloads(task.get("output_data"), {})
    task["constraints"] = jloads(task.get("constraints"), [])
    # lane 是多 Agent 协同的分工标记：前端要显示「第几路」，桥要按它派活
    payload = task.get("payload") or {}
    task["lane"] = payload.get("lane")
    task["lane_key"] = payload.get("lane_key")
    task["lane_label"] = payload.get("lane_label")
    return task


def load_task(task_id: str) -> dict | None:
    return parse_task(q1("SELECT * FROM tasks WHERE id=?", (task_id,)))


def reset_all(force: bool = False) -> None:
    """清空业务表（仅供测试与「重置数据」使用，不动 schema）。

    **会用不可逆的方式删掉项目、任务、报告、事件**，所以这里有一道闸：

    2026-11-25 真实事故（第二次）：整套测试又一次跑在真实 `data/rabbit.db` 上，
    `pertest setUp` 里的 `reset_all()` 把唯一在跑的「渗透测试2」连同 23 条任务、
    43 条执行记录、6 份报告一起删了，只留下 findings/assets 这些不在清单里的表。
    `config._guard_test_data_dir()` 当时没拦住 —— 那种「import 时判一次」的闸门
    依赖 `sys.modules` 里恰好有 unittest，`python tests/xxx.py`、先 import backend
    再 import unittest、或环境里残留 `RABBIT_ALLOW_REAL_DATA=1` 都能绕过去。

    现在闸门装在真正动手的那一刻：只要 DATA_DIR 不是临时目录就直接抛异常，
    想真的清真实库必须显式 `reset_all(force=True)` 或设 `RABBIT_ALLOW_REAL_DATA=1`。

    `settings` 也必须一起清：它是**用户可改的运行时配置**，不属于内置数据。
    早先漏了这张表，于是某个用例把 `orchestrator.task_timeout` 改成 930 之后，
    后面所有用例都在一个「超时 15 分半」的世界里跑 —— 表现是
    `test_no_lease_keeps_old_timeout_behavior` 单独跑通过、整体跑失败，
    排查方向全被带偏（看着像租约逻辑坏了，其实是上个用例留下的设置）。
    清空之后 settings 会**重新按默认值播种**（不是留空）：
    schema 的约定是「默认配置项必须真的落库」，留空会让全新库看起来像坏了，
    而保留旧值又会让上一个用例的改动漏到下一个用例。
    """
    if not force and config.is_real_data_dir() and os.environ.get("RABBIT_ALLOW_REAL_DATA") != "1":
        raise RuntimeError(
            f"拒绝清空真实数据库：{config.DB_PATH}\n"
            "reset_all() 会把项目/任务/报告/事件全部删掉且不可恢复，只允许在临时目录里跑。\n"
            "  · 测试：python -m unittest discover -s tests -t .（会让 tests/__init__.py 指到临时目录）\n"
            "  · 真要清真实库（演示前重置）：reset_all(force=True) 或设 RABBIT_ALLOW_REAL_DATA=1"
        )
    for table in (
        "task_edges", "executions", "tasks", "reports", "approvals",
        "plan_versions", "memories", "events", "llm_usage", "projects", "agents",
        "agent_metrics", "audit", "mcp_servers", "workers", "settings",
        "project_assets", "assets", "traffic_log", "verdict_log", "findings", "payloads",
    ):
        x(f"DELETE FROM {table}")
    # 配置回到默认值：行必须存在（有单独用例断言这一点），值必须是默认的。
    for key, value in config.DEFAULT_SETTINGS.items():
        x("INSERT INTO settings(key, value, updated_at) VALUES(?,?,?)", (key, value, now()))


# -------- audit --------
def audit(actor: str, action: str, target: str = "", detail: Any = None, level: str = "info") -> None:
    insert(
        "INSERT INTO audit(ts, actor, action, target, detail, level) VALUES(?,?,?,?,?,?)",
        (now(), actor, action, target, jdumps(detail or {}), level),
    )


def sleep_ms(ms: int) -> None:
    time.sleep(max(0, ms) / 1000.0)
