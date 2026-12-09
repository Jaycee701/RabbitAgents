"""Orchestrator：DAG 调度引擎。

职责边界（文档第六节）：Rabbit Master 决定做什么，Orchestrator 决定如何可靠地执行。
因此这里只有调度、并发、状态机、重试与恢复，不含任何业务判断。

运行时编排：
lead 任务在执行中通过 create_child_task 动态派生子任务；子任务全部到终态后，
平台把结果批量回传给 lead（Blocked → Ready，第二次派发时以分支回传形式进上下文）。
递归深度 / 树规模 / 单 lead 子任务数都有硬上限，防止 lead 无限派生轰炸目标。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any

from . import assets
from . import artifacts as artifacts_mod
from . import config
from . import dag as dagmod
from . import db, findings as findings_mod, quota, registry, reviewgate, runtimes, security, skills
from . import ledger, memory, payloads as payloads_mod
from . import metrics
from . import traces
from . import verify as verify_mod
from . import usage as usage_mod
from .events import bus
from .master import master

_LOCK = threading.RLock()

# 仍有可能向前推进的任务状态。只要还有任意一个，项目就不算死局。
ADVANCEABLE = frozenset({
    "Draft", "Planning", "Ready", "Assigned", "Running",
    "Waiting Approval", "Reviewing", "Retrying", "Paused",
})


def _orch_limit(env_name: str, default: int, hi: int) -> int:
    raw = (os.environ.get(env_name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(1, min(hi, value))


# 编排上限（可被环境变量覆盖）。
# 2026-11-09：默认值整体放宽 —— 这些上限原本是为了防「lead 无限派生把目标打穿」，
# 实测却成了「一个 lead 最多派 8 个分支」这种硬性限制。现在只保留一个足够大的
# 兜底（防止真正的死循环），不再限制正常的多路取证。
ORCH_MAX_DEPTH = _orch_limit("RABBIT_MAX_ORCH_DEPTH", 8, 64)
ORCH_MAX_TREE = _orch_limit("RABBIT_MAX_ORCH_TREE", 512, 4096)
ORCH_MAX_CHILDREN = _orch_limit("RABBIT_MAX_ORCH_CHILDREN", 64, 512)

# 指名的保护期（秒）：这段时间内只有被指名的终端能领这条子任务。
# 缺了它 prefer_executor 形同虚设 —— claim 的严格轮/放宽轮是同一次请求里
# 背靠背跑完的，指名者晚一次轮询就被别人在放宽轮截走。
ORCH_PREFER_WINDOW_SEC = _orch_limit("RABBIT_PREFER_WINDOW_SEC", 30, 600)

# 自动复核任务（发现 → 验证闭环）的每项目上限。docstring 与判定共用这一个常量，
# 别再各写各的数字（2026-12-02 评审：docstring 写 3、代码判 8，两处漂移）。
AUTO_VERIFY_MAX_PER_PROJECT = 8


def _prefer_deadline(seconds: int | None = None) -> str:
    """指名保护期的截止时间戳（与 db.now() 同格式，便于比较）。"""
    span = ORCH_PREFER_WINDOW_SEC if seconds is None else int(seconds)
    return (datetime.now(timezone.utc).astimezone()
            + timedelta(seconds=span)).isoformat(timespec="milliseconds")

_FINDINGS_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]+?)```")


def _strip_findings_fence(text: str, has_findings: bool = False) -> str:
    """剥离上游产出中已结构化提取的 findings JSON 代码块，避免双倍传输。

    结构化 findings 已通过 `upstream[i]["findings"]` 单独送达下游；若正文里再保留同一份
    JSON 代码块，不仅重复消耗输入 token，还会占满 `_trim_upstream` 的尾部 1200 字预算。
    仅当代码块是合法 JSON 对象且包含 `findings` 列表（空列表或已提取列表）时剥离，
    正文中的普通命令/配置/响应示例块原样保留。
    """
    s = str(text or "")
    if "findings" not in s or "```" not in s:
        return s

    def _repl(m: re.Match) -> str:
        raw = m.group(1).strip()
        if "findings" not in raw or not raw.startswith("{"):
            return m.group(0)
        try:
            obj = json.loads(raw)
        except ValueError:
            return m.group(0)
        if isinstance(obj, dict) and isinstance(obj.get("findings"), list):
            if not obj["findings"] or has_findings:
                return ""
        return m.group(0)

    return _FINDINGS_FENCE_RE.sub(_repl, s).rstrip()


def _trim_upstream(text: str, head: int = 3200, tail: int = 1200) -> str:
    """截断上游产出再喂给下游。

    实测：单任务产出中位 1.4 万字符、最长 11 万字符，而它会被**每个**下游任务
    完整吃一遍（5 路并行就是 5 倍输入）。产出的大头是叙述性复述，下游真正需要
    的是结论与证据，通常在开头和结尾。

    策略：超长时保留头 3200 / 尾 1200 字符，中间标注省略。
    结构化 findings 单独走 `findings` 字段，**不截断** —— 那是硬信息。
    """
    s = str(text or "")
    if len(s) <= head + tail + 200:
        return s
    return (
        s[:head]
        + f"\n\n…（中间省略 {len(s) - head - tail} 字符，完整产出见任务详情）…\n\n"
        + s[-tail:]
    )


# 上游 output_data 里这些键是「过程/冗余」：一个任务的 steps 动辄上千行，
# findings 已经单独送到 upstream[i]["findings"]，raw/usage 与下游无关。
# 以前 data 原样搭进上下文，等于把同一条链路的数据重复投喂 N 次（扇出即 N 倍）。
_UPSTREAM_DROP_KEYS = frozenset({
    "steps", "prompt_sent", "prompt", "findings", "raw", "usage", "artifacts",
    "stderr", "stdout", "trace", "traces", "events",
})


def _trim_upstream_data(data: Any, max_bytes: int = 2048) -> dict:
    """把上游结构化产出压到可接受体积，再随上下文送下去。

    只保留「结论型」字段；单条超长字符串截到 300 字、长列表只留前 8 条、嵌套
    dict 只留浅层。总预算（UTF-8 字节）超过 max_bytes 就整段丢尾部并标记
    `_trimmed`，而不是把一个 200KB 的 data 塞进每个下游任务的提示词里。
    """
    if not isinstance(data, dict):
        return {}

    def _shrink(value: Any, depth: int = 0) -> Any:
        if isinstance(value, str):
            return value if len(value) <= 300 else value[:300] + "…"
        if isinstance(value, (int, float, bool)) or value is None:
            return value
        if isinstance(value, dict):
            if depth >= 1:
                return {k: _shrink(v, depth + 1) for k, v in list(value.items())[:6]
                        if str(k) not in _UPSTREAM_DROP_KEYS}
            return {k: _shrink(v, depth + 1) for k, v in value.items()
                    if str(k) not in _UPSTREAM_DROP_KEYS}
        if isinstance(value, (list, tuple)):
            return [_shrink(v, depth + 1) for v in list(value)[:8]]
        return str(value)[:120]

    cleaned = {str(k): _shrink(v) for k, v in data.items() if str(k) not in _UPSTREAM_DROP_KEYS}
    try:
        raw = db.jdumps(cleaned).encode("utf-8")
    except (TypeError, ValueError):
        return {}
    if len(raw) <= max_bytes:
        return cleaned
    out: dict[str, Any] = {}
    used = 2  # 预留 {} 的体积
    for key, value in cleaned.items():
        try:
            size = len(db.jdumps({key: value}).encode("utf-8"))
        except (TypeError, ValueError):
            continue
        if used + size > max_bytes:
            continue
        out[key] = value
        used += size
    out["_trimmed"] = True
    return out


# 分支回传语义：
# 回传是证据，不是命令 —— lead 必须先核对交付物，不许自动重试或加开任务。
ORCH_RETURN_PREAMBLE = (
    "【分支回传】以下是你此前派生的子任务结果。请先核对每个分支的交付物再汇总；"
    "不要因这条回传自动重试失败的分支，也不要因此创建额外任务；"
    "尚有分支未完成时，先说明进展。"
)


# 交战规则（ROE）内置模板。用户可在「系统设置 → 交战规则」里整段替换；
# 没自定义过就用这份。用 {scope} 占位而不是直接拼字符串，是为了让自定义模板
# 也能拿到授权范围 —— 否则用户改一次模板，新建项目的 ROE 里就再没有边界声明了。
BUILTIN_ROE_TEMPLATE = (
    "## 交战规则（ROE）\n\n"
    "- 授权范围：{scope}\n"
    "- 只执行与目标直接相关的最小必要动作；范围外资产只记录、不触碰。\n"
    "- 禁止破坏性操作（拒绝服务、数据删除/篡改、写入文件）；destructive 级动作必须先走审批。\n"
    "- 控制请求速率；触发 WAF/限流即停，不换姿势绕过。\n"
    "- 获取到的凭据/会话仅用于本项目验证，不得外传或持久化到本项目之外。\n"
    "- 拿不准会不会造成破坏时：停止、如实上报，等人决策。"
)

# 只认这四个占位符。别用 str.format：模板是用户自由文本，里面的花括号
# （JSON 片段、正则、示例代码）不该被当成格式语法，遇到未知占位符原样保留即可。
ROE_PLACEHOLDERS = ("scope", "targets", "name", "goal")
_ROE_TOKEN = re.compile(r"\{(" + "|".join(ROE_PLACEHOLDERS) + r")\}")


def roe_template() -> str:
    """当前生效的模板原文：库里没存（或存了空白）就回落到内置模板。"""
    try:
        custom = db.get_setting("roe.default_template", "")
    except Exception:  # noqa: BLE001 - DB 未初始化时（少量单测直调）也要能出内置模板
        custom = ""
    custom = str(custom or "")
    return custom[:20000] if custom.strip() else BUILTIN_ROE_TEMPLATE


def render_roe_template(template: str, targets: list[str] | None = None,
                        name: str = "", goal: str = "") -> str:
    """把模板里的占位符换成项目信息；授权范围为空时用内置文案显式声明。"""
    scope = ", ".join(str(t).strip() for t in (targets or []) if str(t).strip())
    if not scope:
        scope = "（未声明 —— 本项目只能执行无目标任务）"
    values = {
        "scope": scope,
        "targets": scope,          # 直觉别名：写 {targets} 和 {scope} 等价
        "name": str(name or "").strip() or "（未命名项目）",
        "goal": str(goal or "").strip() or "（未填写目标）",
    }
    return _ROE_TOKEN.sub(lambda m: values[m.group(1)], str(template or ""))


def default_roe(targets: list[str] | None = None, *, name: str = "", goal: str = "") -> str:
    """项目创建时的默认交战规则（ROE）。用户可整段改写，派发时强制注入。"""
    return render_roe_template(roe_template(), targets, name=name, goal=goal)[:20000]


class Orchestrator:
    def __init__(self) -> None:
        self._executor: ThreadPoolExecutor | None = None
        self._executor_size = 0
        self._scheduler: threading.Thread | None = None
        self._running = False
        self._tick_lock = threading.Lock()
        self._inflight: set[str] = set()
        self._tried: dict[str, list[str]] = {}
        self._none_events: dict[str, float] = {}
        # 「等拉取型 Agent 来领」的事件节流。和 _none_events 分开记：
        # 一个是告警（派不出去），一个是常态（等 claim），混在一起会互相把对方压掉。
        self._claim_events: dict[str, float] = {}

    # -------- 生命周期 --------
    def start(self) -> None:
        with _LOCK:
            if self._running:
                return
            # 上界 clamp：设置页白名单放行 orchestrator.*，若写入 999999 会
            # 造出巨量线程并让容量计算失效。64 足够单机调度，兜底防呆。
            size = max(1, min(64, db.setting_int("orchestrator.max_workers", 4)))
            self._executor = ThreadPoolExecutor(max_workers=size, thread_name_prefix="rabbit-worker")
            self._executor_size = size
            self._running = True
            self._scheduler = threading.Thread(target=self._loop, name="rabbit-scheduler", daemon=True)
            self._scheduler.start()

    def shutdown(self) -> None:
        # 持锁：与 start() 的竞态（shutdown 后 start 复活已停实例）靠这把锁收口。
        with _LOCK:
            self._running = False
            executor = self._executor
            self._executor = None
            if executor:
                executor.shutdown(wait=False, cancel_futures=True)

    @property
    def inflight(self) -> int:
        return len(self._inflight)

    def _kick(self) -> None:
        """催一次调度：起一条一次性线程跑 tick，让界面动作立刻有反馈。

        **只在调度循环真的跑着的时候才开线程。** 没启动时（单元测试、
        脚本里的一次性调用）开出来的线程是一条没人管的后台循环：
        它会继续 tick 一个可能已经被销毁或重置的库，测试之间互相污染
        （表现是「上一个用例留下的线程把下一个用例的任务状态改了」），
        真实进程里也只会多一条空转线程。没启动时调用方要同步效果就自己调 tick()。
        """
        if not self._running:
            return
        threading.Thread(target=self.tick, name="rabbit-kick", daemon=True).start()

    # 公开别名：api 层不该直接摸私有成员（分层泄漏，2026-12-02 评审）。
    def kick(self) -> None:
        """催一次调度（公开入口，等价 _kick）。"""
        self._kick()

    def auto_verify_findings(self, task: dict, found: list[dict],
                             force: bool = False) -> int:
        """把未复现的高危结论派生成复核任务（公开入口）。"""
        return self._auto_verify_findings(task, found, force=force)

    # -------- 对外动作 --------
    def launch(self, project_id: str) -> dict:
        project = db.q1("SELECT * FROM projects WHERE id=?", (project_id,))
        if not project:
            raise ValueError("项目不存在")
        if project["status"] in ("Planning", "Running", "Reviewing"):
            # 重复点「启动」不该再生成一整套任务：plan 是追加语义，
            # 第二次 launch 会让同一目标出现两批节点，各跑一遍。
            raise RuntimeError("项目正在运行中，不能重复启动；如需重跑请先取消当前项目")
        if project["status"] == "Paused":
            # 暂停项目重新点启动 = 恢复，不是重新规划。照旧走 plan 会再插一整套重复任务。
            db.x("UPDATE projects SET status='Running', paused_reason='', updated_at=? WHERE id=?",
                 (db.now(), project_id))
            bus.publish("project.resumed", f"项目从暂停恢复：{project['name']}",
                        project_id=project_id, actor="operator")
            self._kick()
            return {"project_id": project_id, "version": 0, "tasks": 0, "mode": "resume",
                    "summary": "项目已从暂停状态恢复，继续调度"}
        # 前置校验：一个 Agent 都没有时直接拒绝，别让项目跑成一批注定失败的节点。
        # 这是移除内置 Native Agent 之后必须有的门禁 —— 以前无论用户配没配，
        # 总有个平台自带的执行器兜着，现在没有就是没有。
        blocker = registry.launch_blocker()
        if blocker:
            raise RuntimeError(blocker)
        project["targets"] = db.jloads(project.get("targets"), [])
        # TOCTOU 收口：上面「查 status 再 UPDATE」两并发启动会双双通过检查，
        # 各规划出一批任务。改成条件 UPDATE 原子抢占规划权，rowcount!=1 即有人
        # 已经在规划（或状态已变），直接报错而不是静默双跑。
        claimed = db.x(
            "UPDATE projects SET status='Planning', updated_at=? "
            "WHERE id=? AND status NOT IN ('Planning','Running','Reviewing')",
            (db.now(), project_id),
        )
        if claimed != 1:
            raise RuntimeError("项目已被并发启动，正在规划或运行中，请刷新后查看")
        # 清除上轮探索循环状态（重启动项目时允许重新走满轮次）
        db.x("DELETE FROM settings WHERE key IN (?, ?)", (f"loop.round:{project_id}", f"loop.done:{project_id}"))
        bus.publish(
            "project.started",
            f"项目启动：{project['name']}",
            project_id=project_id,
            actor="Rabbit Master",
            payload={"goal": project.get("goal"), "targets": project.get("targets")},
        )
        try:
            result = master.plan_project(project)
        except Exception:
            # 规划失败不能让项目停在 Planning 僵尸态（界面永远转圈）。
            # 回滚到 Draft，用户改完再启；事件留痕说明原因。
            db.x("UPDATE projects SET status='Draft', updated_at=? WHERE id=?", (db.now(), project_id))
            bus.publish(
                "project.plan_failed",
                f"项目「{project['name']}」规划失败，已回退到草稿态",
                project_id=project_id, actor="Rabbit Master", level="error",
            )
            raise
        self.start()
        # 立即触发一次调度，不必等下一个 tick
        self._kick()
        if result.get("pending"):
            # 拉取型主 Agent 还没交回计划：项目停在 Planning，等它 claim 规划任务。
            # 这里不返回 task_ids —— 子任务要等主 Agent 拆完才存在。
            return {
                "project_id": project_id,
                "version": 0,
                "tasks": 0,
                "mode": result.get("mode") or "agent-queued",
                "summary": result.get("summary", ""),
                "pending": True,
                "plan_task_id": result.get("task_id"),
                "plan_agent": result.get("agent"),
            }
        return {
            "project_id": project_id,
            "version": result["version"],
            "tasks": len(result["task_ids"]),
            "mode": result["plan"].get("mode"),
            "summary": result["plan"].get("summary", ""),
        }

    def cancel_project(self, project_id: str, reason: str = "", actor: str = "operator") -> int:
        """取消项目。reason 会落 paused_reason —— 内部自动取消也必须给。

        以前只有 API 层校验理由，engine 内部直接调这条时不带说明，结果项目
        停在 Cancelled 而 paused_reason 是空的，事后没人说得清为什么放弃。
        """
        rows = db.q(
            "SELECT id FROM tasks WHERE project_id=? AND status NOT IN ('Completed','Failed','Cancelled')",
            (project_id,),
        )
        with db.tx():
            for row in rows:
                db.x("UPDATE tasks SET status='Cancelled', updated_at=? WHERE id=?", (db.now(), row["id"]))
                db.x(
                    "UPDATE executions SET status='Interrupted', finished_at=?, error=? "
                    "WHERE task_id=? AND status='Running'",
                    (db.now(), f"项目被取消：{(reason or '')[:120]}", row["id"]),
                )
                self._inflight.discard(row["id"])
            reason = str(reason or "").strip() or "未说明理由（平台内部取消）"
            db.x(
                "UPDATE projects SET status='Cancelled', paused_reason=?, updated_at=? WHERE id=?",
                (reason[:500], db.now(), project_id),
            )
        bus.publish("project.cancelled", f"项目已取消：{reason[:80]}",
                    project_id=project_id, actor=actor, level="warn")
        db.audit(actor, "project.cancel", project_id, {"tasks": len(rows), "reason": reason})
        return len(rows)

    # 只有终态任务能删。正在跑 / 排队 / 等审批的任务一旦抽走底层数据，
    # 后台线程会拿着失效的 execution_id 回来 report，轻则报错重则污染别的任务。
    DELETABLE = {"Completed", "Failed", "Cancelled", "Partially Completed"}
    BUSY_STATES = {"Ready", "Assigned", "Running", "Retrying", "Reviewing",
                   "Blocked", "Waiting Approval", "Planning", "Paused"}

    def delete_task(self, task_id: str, actor: str = "operator") -> dict | None:
        """删除单个终态任务，并把它的依赖关系「转接」而不是「断开」。

        2026-11-18：看板要能单独删任务。难点不在 DELETE 本身，而在依赖 ——
        如果 A→B→C 里删掉 B，直接删边会让 C 永远等一个不存在的上游；
        把 B 的依赖原样接到 C（A→C），C 仍能正常解锁，整个 DAG 保持连贯。
        成本记录（llm_usage）刻意保留：钱已经花了，删任务不能把账抹掉。
        """
        task = db.q1("SELECT * FROM tasks WHERE id=?", (task_id,))
        if not task:
            return None
        status = str(task.get("status") or "")
        if status in self.BUSY_STATES:
            raise ValueError(f"任务当前状态为 {status}，不能删除；请先取消或等它结束")
        if status not in self.DELETABLE:
            raise ValueError(f"任务状态 {status} 不允许删除")

        project_id = task.get("project_id")
        # 1) 依赖转接：谁依赖我，就改为依赖我的上游
        ups = [r["depends_on"] for r in db.q(
            "SELECT depends_on FROM task_edges WHERE task_id=?", (task_id,))]
        reconnected = []
        # 全部写操作套一个事务：中途崩溃（进程被杀/断电）不再留下
        # 「边已删、任务还在」的半删状态 —— 那种撕裂只能靠人工改库。
        with db.tx():
            for row in list(db.q("SELECT task_id FROM task_edges WHERE depends_on=?", (task_id,))):
                child = row["task_id"]
                # 先删掉 child→被删任务 的边，再把被删任务的上游逐条接给 child
                db.x("DELETE FROM task_edges WHERE task_id=? AND depends_on=?", (child, task_id))
                for up in ups:
                    if up == child:            # 自环保护
                        continue
                    exists = db.q1("SELECT 1 FROM task_edges WHERE task_id=? AND depends_on=?",
                                   (child, up))
                    if not exists:
                        db.x("INSERT INTO task_edges(task_id, depends_on, relation) VALUES(?,?,'dependency')",
                             (child, up))
                        reconnected.append({"child": child, "depends_on": up})

            # 2) 清关联表。executions/approvals/verdict_log/traffic_log 是该任务的痕迹，
            #    任务都没了留着就是孤儿；llm_usage 和 events 是账本/审计，必须保留。
            for table in ("task_edges", "executions", "approvals", "verdict_log", "traffic_log"):
                db.x(f"DELETE FROM {table} WHERE task_id=?", (task_id,))
            db.x("DELETE FROM task_edges WHERE depends_on=?", (task_id,))
            db.x("DELETE FROM tasks WHERE id=?", (task_id,))
            # 3) meta.children 里如果登记过这个任务，父任务也要摘掉（同时兼容 parent_id 与 parent_task），
            #    否则详情弹窗显示幽灵子任务，或 lead 被已删子任务永久阻塞。
            for pid_col in ("parent_id", "parent_task"):
                parent_tid = task.get(pid_col)
                if not parent_tid:
                    continue
                parent = db.q1("SELECT id, meta FROM tasks WHERE id=?", (parent_tid,))
                if parent:
                    meta = db.jloads(parent.get("meta"), {}) or {}
                    kids = [c for c in (meta.get("children") or []) if c != task_id]
                    if kids != (meta.get("children") or []):
                        meta["children"] = kids
                        db.x("UPDATE tasks SET meta=?, updated_at=? WHERE id=?",
                             (db.jdumps(meta), db.now(), parent["id"]))

        # 事务提交后才能做的两步：metrics 累加器按 executions 明细重算，
        # 任务行已删；_inflight 摘掉在飞标记（set 操作 GIL 原子，此处仅为口径一致）。
        registry.rebuild_metrics()
        self._inflight.discard(task_id)

        db.audit(actor, "task.delete", project_id,
                 {"task_id": task_id, "title": task.get("title"),
                  "status": status, "reconnected": len(reconnected)})
        bus.publish("task.deleted", f"任务已删除：{task.get('title') or task_id}",
                    project_id=project_id, actor=actor, level="warn",
                    payload={"task_id": task_id, "reconnected": len(reconnected)})
        return {
            "id": task_id, "project_id": project_id, "title": task.get("title"),
            "reconnected": len(reconnected),
            "hint": (f"已将 {len(reconnected)} 条依赖转接到上游，下游任务不会被卡住"
                     if reconnected else "该任务无下游依赖，可直接删除"),
        }

    def retry_task(self, task_id: str, kick: bool = True) -> dict | None:
        """把任务重新排队。

        `kick=False` 给批量重排用：一次接口调用里重排 N 个任务时，
        每个都开一条调度线程毫无意义，调用方最后统一 tick 一次就够。
        """
        task = db.q1("SELECT * FROM tasks WHERE id=?", (task_id,))
        if not task:
            return None
        # 人工重排队必须清掉「等不到 Agent」的计时：否则下一次 dispatch 会拿旧时间戳
        # 立刻判超时，表现为「点了重新排队，任务瞬间又变回 Failed」。
        meta = db.jloads(task.get("meta"), {}) or {}
        # 人工重排队要重置本轮尝试次数：否则 attempts 已到 max_attempts 的任务
        # 再失败一次就直接被判死，reassign 分支永远走不到 —— 用户明明手动给了它新机会。
        if int(task.get("attempts") or 0) > 0:
            history = list(meta.get("attempts_history") or [])
            history.append({"attempts": int(task.get("attempts") or 0), "reset_at": db.now()})
            meta["attempts_history"] = history[-5:]
        for key in ("no_agent", "no_agent_since", "retry_after", "waiting_claim"):
            meta.pop(key, None)
        # 人工重排队等于「重新给一次机会」：自动重发预算也一并清零，
        # 否则上一轮用光的配额会压住这一轮，用户点完重排还是走两步就判死。
        meta.pop("auto_requeues", None)
        # 旧执行必须先作废：否则它稍后的回报会被当成"当前这次执行"落定，
        # 把人工重排队后的新 attempt 覆盖掉。
        db.x(
            "UPDATE executions SET status='Interrupted', finished_at=?, error=? "
            "WHERE task_id=? AND status='Running'",
            (db.now(), "任务被人工重新排队，旧执行作废", task_id),
        )
        db.x(
            "UPDATE tasks SET status='Ready', error='', agent_id=NULL, attempts=0, current_execution_id='', "
            "meta=?, updated_at=? WHERE id=?",
            (db.jdumps(meta), db.now(), task_id),
        )
        self._tried.pop(task_id, None)
        # 下游那些「因为这件事失败」被级联判死的任务，跟着活过来。
        # 不做这一步，用户点了重新排队也只是救活一个节点，下游仍旧 Failed，
        # 看板上看起来「重排没用」。
        try:
            from .master import decomposer as _dec

            _dec.revive_dependents(task["project_id"], task_id)
        except Exception:  # noqa: BLE001 - 复活下游是加分项，不能拖垮重排队本身
            pass
        # 项目已经收尾时，光把任务改回 Ready 没人会来调度（tick 只看 Planning/Running/Reviewing），
        # 表现为"点了重新排队但什么都不发生"。这里把项目重新拉回 Running。
        project = db.q1("SELECT * FROM projects WHERE id=?", (task["project_id"],))
        if project and project["status"] in ("Completed", "Failed", "Partially Completed", "Cancelled", "Paused"):
            # Paused 也必须能靠"重新排队"回到调度：预算熔断之后没有别的恢复入口，
            # 不把 Paused 放进这个列表，项目就永远停在暂停态。
            db.x(
                "UPDATE projects SET status='Running', paused_reason='', updated_at=? WHERE id=?",
                (db.now(), project["id"]),
            )
            bus.publish(
                "project.resumed",
                f"已收尾项目因人工重排队回到调度：{project['name']}",
                project_id=project["id"],
                task_id=task_id,
                actor="operator",
            )
        bus.publish(
            "task.retry_manual",
            f"人工重排队：{task['title']}",
            project_id=task["project_id"],
            task_id=task_id,
            actor="operator",
        )
        db.audit("operator", "task.retry", task_id)
        if kick:
            self._kick()
        return db.q1("SELECT * FROM tasks WHERE id=?", (task_id,))

    # -------- 调度循环 --------
    def _loop(self) -> None:
        last_error = {"msg": "", "ts": 0.0}
        while self._running:
            try:
                self.tick()
                last_error["msg"] = ""
            except Exception as exc:  # noqa: BLE001 - 调度线程必须保活
                msg = f"{type(exc).__name__}: {exc}"
                # 同一异常 10 秒内只记一条，避免把事件表刷爆
                if msg != last_error["msg"] or time.time() - last_error["ts"] > 10:
                    last_error.update(msg=msg, ts=time.time())
                    bus.publish("system.error", f"调度循环异常：{msg}", actor="Orchestrator", level="error")
            time.sleep(0.4)

    def tick(self) -> None:
        if not self._tick_lock.acquire(blocking=False):
            return
        try:
            self._tick_locked()
        finally:
            self._tick_lock.release()

    def _tick_locked(self) -> None:
        self._orchestration_sweep()
        # 心跳清扫必须挂在 tick 上，不能只靠 claim/注册时顺带做
        # （workers.sweep_stale 原来只在两处惰性调用）。
        # 反例：所有桥进程都死了 → 没有任何 claim → sweep_stale 永远不被调用 →
        # Agent 的 status 一直停在 online，界面上显示「4 个可用」，
        # 而任务却报「没有空闲的 Agent 能接」。要等用户重新起桥才会被扫到。
        # 放在这里定时跑，桥一断就能在 HEARTBEAT_TIMEOUT 之后转成 offline。
        from . import workers as workers_mod

        try:
            workers_mod.sweep_stale()
        except Exception as exc:  # noqa: BLE001 - 清扫失败不该拖垮整个 tick
            bus.publish("system.error", f"心跳清扫异常：{type(exc).__name__}: {exc}",
                        actor="Orchestrator", level="warn")
        # 状态对账：每 10 秒一次就够（它修的是「已经撕裂且不会再自愈」的记录，
        # 不必每 0.4s 扫一遍全表）
        if time.time() - getattr(self, "_last_reconcile", 0.0) >= 10:
            self._last_reconcile = time.time()
            try:
                self._reconcile_states()
            except Exception as exc:  # noqa: BLE001
                bus.publish("system.error", f"状态对账异常：{type(exc).__name__}: {exc}",
                            actor="Orchestrator", level="warn")
        # 验证超时回收：卡在 verifying 太久（复核任务失败/桥挂掉/领了不干）
        # 就打回 open 重新排队。没有这一步，发现会永久停在 verifying —— 死锁。
        # 每 10 分钟扫一次足够（阈值是小时级）。
        if time.time() - getattr(self, "_last_reclaim", 0.0) >= 600:
            self._last_reclaim = time.time()
            try:
                reclaimed = verify_mod.reclaim_stale()
                if reclaimed:
                    bus.publish("finding.verify_reclaimed",
                                f"{reclaimed} 条发现的验证超时，已打回待验证队列",
                                actor="Verifier", level="warn")
            except Exception as exc:  # noqa: BLE001
                bus.publish("system.error", f"验证回收异常：{type(exc).__name__}",
                            actor="Verifier", level="warn")
            # 经验库与审批记录的时教清扫：两件事原来都没有定时入口，
            # 要么靠 API 偶然调到，要么永远不跑 —— 过期的经验会被当有效知识
            # 注入任务上下文，过期审批也一直占着待审列表。
            try:
                expired_mem = memory.expire_stale()
                if expired_mem:
                    bus.publish("memory.expired", f"{expired_mem} 条过期经验已归档",
                                actor="Rabbit Master", level="info")
            except Exception as exc:  # noqa: BLE001
                bus.publish("system.error", f"经验库清扫异常：{type(exc).__name__}",
                            actor="Rabbit Master", level="warn")
            try:
                expired_appr = security.expire_old()
                if expired_appr:
                    bus.publish("approval.expired", f"{expired_appr} 条过期审批已失效",
                                actor="operator", level="info")
            except Exception as exc:  # noqa: BLE001
                bus.publish("system.error", f"审批清扫异常：{type(exc).__name__}",
                            actor="operator", level="warn")

        active = db.q("SELECT * FROM projects WHERE status IN ('Planning','Running','Reviewing')")
        for project in active:
            project["targets"] = db.jloads(project.get("targets"), [])
            self._tick_project(project)
        # 超时检查
        from .master import supervisor

        for task in supervisor.check_timeouts():
            # 超时的执行线程可能一直卡在运行时里不返回；不在这里主动释放 inflight，
            # 任务会被永远挡在 `_dispatch` 的第一句（"已在飞行中"），项目永久 Running。
            self._inflight.discard(task["id"])
            reason = str(task.get("_timeout_reason") or "执行超时")
            self._handle_failure(task, reason, agent_id=task.get("agent_id") or "")

    def _reconcile_states(self) -> list[dict]:
        """状态对账：执行记录与任务状态互相打架时，把能自愈的那一方补齐。

        `_settle` 的写入顺序是「先写任务 Completed（约 L1009）→ 再写执行 Succeeded
        （约 L1036）」，两步之间没有事务包裹。中途崩掉、或远端回报在落库途中被丢弃，
        就会留下两种撕裂，影响完全不同：

        · 任务 Completed / 执行 Running —— 崩在两步之间（少见）。
          后果轻：详情面板一直显示「执行中」，但任务本身已终态，
          supervisor 也不会去动它（它只看执行态任务）。

        · 任务 Running / 执行 Succeeded —— 回报丢了，或有人手工改过库（少见但重）。
          后果重：任务不在 Ready 里、调度器不管它；执行已结束、超时判定也不管它。
          于是**永久卡死**，界面上表现为「1 个任务执行中」的进度永远差一格，
          只能手工改库才能出来 —— 这正是本方法存在的理由。

        对账**不重跑审查**：能走到「执行 Succeeded」说明审查那一关已经过了
        （Succeeded 是在审查之后写的）。这里只补状态机的一致性，并用事件留痕，
        免得有人看到状态自己变了却找不到原因。
        """
        fixed: list[dict] = []

        # ── 方向 A：任务还挂在执行态，但当前执行早已收尾 ──
        rows = db.q(
            "SELECT t.id, t.title, t.status AS task_status, t.project_id, "
            "       t.current_execution_id, t.attempts, "
            "       e.status AS exec_status, e.output AS exec_output, "
            "       e.latency_ms, e.error AS exec_error "
            "FROM tasks t JOIN executions e ON e.id = t.current_execution_id "
            "WHERE t.status IN ('Running','Assigned') "
            "  AND e.status IN ('Succeeded','Failed','Interrupted')"
        )
        for row in rows:
            tid = row["id"]
            task = db.load_task(tid)
            if not task:
                continue
            exec_status = row["exec_status"]

            if exec_status == "Succeeded":
                out = str(row.get("exec_output") or "")
                db.x(
                    "UPDATE tasks SET status='Completed', output=?, error='', updated_at=? "
                    "WHERE id=? AND status IN ('Running','Assigned')",
                    (out, db.now(), tid),
                )
                reason = f"对账补齐：执行已成功但任务仍停在 {row['task_status']}"
                bus.publish(
                    "task.reconciled",
                    f"状态对账：任务「{row['title']}」的执行早已成功，已补齐为完成（未重新审查）",
                    project_id=row["project_id"],
                    task_id=tid,
                    actor="Orchestrator",
                    level="warn",
                    payload={"execution_id": row["current_execution_id"],
                             "from": row["task_status"], "to": "Completed",
                             "reason": reason},
                    idempotency_key=f"task.reconciled:{tid}:{row['current_execution_id']}",
                )
                self._inflight.discard(tid)
                # 对账补成完成也算「上游完成」，下游同样要复活 ——
                # 否则这条冷路径会留下和主路径不一致的行为。
                self._revive_downstream(task)
                fixed.append({"task_id": tid, "to": "Completed", "reason": reason})

            elif exec_status == "Interrupted":
                # 执行被判作废（旧 attempt / 人工重排队），任务却没人接回来。
                # 退回 Ready 让调度器重新派，比直接判失败合理。
                db.x(
                    "UPDATE tasks SET status='Ready', agent_id=NULL, current_execution_id='', "
                    "updated_at=? WHERE id=? AND status IN ('Running','Assigned')",
                    (db.now(), tid),
                )
                reason = "对账补齐：执行已作废，任务退回待派发"
                bus.publish(
                    "task.reconciled",
                    f"状态对账：任务「{row['title']}」的执行已作废，已退回 Ready 重新排队",
                    project_id=row["project_id"], task_id=tid,
                    actor="Orchestrator", level="warn",
                    payload={"execution_id": row["current_execution_id"],
                             "from": row["task_status"], "to": "Ready"},
                    idempotency_key=f"task.reconciled:{tid}:{row['current_execution_id']}:ready",
                )
                self._inflight.discard(tid)
                fixed.append({"task_id": tid, "to": "Ready", "reason": reason})

            else:  # Failed
                reason = f"对账补齐：执行已失败（{str(row.get('exec_error') or '')[:120]}）"
                self._inflight.discard(tid)
                self._handle_failure(task, reason, agent_id=task.get("agent_id") or "")
                fixed.append({"task_id": tid, "to": "failure-path", "reason": reason})

        # ── 方向 B：任务已终态，但执行记录还挂着 Running ──
        rows = db.q(
            "SELECT e.id AS eid, e.error, t.id AS tid, t.status AS task_status, t.title, t.project_id "
            "FROM tasks t JOIN executions e ON e.id = t.current_execution_id "
            "WHERE t.status IN ('Completed','Failed','Cancelled') AND e.status = 'Running'"
        )
        for row in rows:
            # 任务已经走到终态，执行记录挂在 Running 只会让详情面板骗人。
            # 按任务的实际终态回填，别反过来把任务改回去。
            exec_status = "Succeeded" if row["task_status"] == "Completed" else "Interrupted"
            db.x(
                "UPDATE executions SET status=?, finished_at=?, error=? WHERE id=? AND status='Running'",
                (exec_status, db.now(),
                 "" if exec_status == "Succeeded" else f"对账收尾：任务已是 {row['task_status']}",
                 row["eid"]),
            )
            bus.publish(
                "task.reconciled",
                f"状态对账：任务「{row['title']}」已{('完成' if row['task_status'] == 'Completed' else '结束')}，"
                f"其执行记录一并收尾",
                project_id=row["project_id"], task_id=row["tid"],
                actor="Orchestrator", level="warn",
                payload={"execution_id": row["eid"], "to": exec_status},
                idempotency_key=f"task.reconciled:exec:{row['eid']}",
            )
            fixed.append({"task_id": row["tid"], "to": f"exec:{exec_status}",
                          "reason": "任务已终态，执行记录收尾"})

        return fixed

    def _tick_project(self, project: dict) -> None:
        project_id = project["id"]
        from .master import decomposer

        decomposer.refresh_blocked(project_id)
        tasks = db.q("SELECT * FROM tasks WHERE project_id=?", (project_id,))
        if not tasks:
            return

        # 「重规划」不能是死胡同。
        # 早先 decision=replan 只把状态写成 Retrying、再打个 meta.replan_requested
        # 标记，**全平台没有任何地方消费它** —— 任务就永久停在「重规划中」，
        # 既不在 Ready 里（调度器不管），也不在 Failed 里（人看得见）。
        # 现在就地重排：清标记、回 Ready、沿用原任务行（不新建同名任务）。
        # 次数由 attempts 兜住（每次派发 +1），到上限 replanner 自己会转 fail。
        for task in [t for t in tasks if t["status"] == "Retrying"]:
            meta = db.jloads(task.get("meta"), {}) or {}
            if not meta.get("replan_requested"):
                continue
            meta.pop("replan_requested", None)
            changed = db.x(
                "UPDATE tasks SET status='Ready', error='', agent_id=NULL, "
                "current_execution_id='', meta=?, updated_at=? "
                "WHERE id=? AND status='Retrying'",
                (db.jdumps(meta), db.now(), task["id"]),
            )
            if changed == 1:
                task["status"] = "Ready"
                bus.publish(
                    "task.requeued",
                    f"重新规划后就地重排「{task['title']}」（沿用原任务，不新建）",
                    project_id=project_id,
                    task_id=task["id"],
                    actor="Rabbit Master",
                    level="warn",
                    payload={"reason": "replan"},
                )

        # 审批恢复 / 审批终结：已批准的回 Ready；被驳回或过期的直接失败。
        # 以前只处理"批准"，被驳回的任务会永远停在 Waiting Approval ——
        # 它又属于 ADVANCEABLE，死局收敛也永远等不到，项目就永久 Running。
        for task in tasks:
            if task["status"] != "Waiting Approval":
                continue
            if security.has_approved(project_id, task["id"], task):
                db.x("UPDATE tasks SET status='Ready', updated_at=? WHERE id=? AND status='Waiting Approval'",
                     (db.now(), task["id"]))
                bus.publish(
                    "task.resumed",
                    f"审批通过，恢复执行：{task['title']}",
                    project_id=project_id,
                    task_id=task["id"],
                    actor="Orchestrator",
                )
                task["status"] = "Ready"
                continue
            state = security.approval_state(project_id, task["id"])
            if state in ("rejected", "expired"):
                reason = "审批被驳回" if state == "rejected" else "审批已过期，请重新发起"
                db.x(
                    "UPDATE tasks SET status='Failed', error=?, updated_at=? WHERE id=? AND status='Waiting Approval'",
                    (reason, db.now(), task["id"]),
                )
                task["status"] = "Failed"
                bus.publish(
                    "task.failed",
                    f"放弃「{task['title']}」：{reason}",
                    project_id=project_id,
                    task_id=task["id"],
                    actor="Security Center",
                    level="error",
                    payload={"approval_state": state},
                )

        if all(t["status"] in ("Completed", "Failed", "Cancelled") for t in tasks):
            self._finish_project(project, tasks)
            return

        # 死局收敛：上游失败后下游会永久 Blocked，如果此时已经没有任何「可能推进」的任务，
        # 项目就会永远挂在 Running。这里主动判定并把阻塞任务记为失败，然后正常收尾。
        blocked = [t for t in tasks if t["status"] == "Blocked"]
        if blocked and not any(t["status"] in ADVANCEABLE for t in tasks):
            # 标记用常量：它是「被级联判死」的唯一证据，上游补完后要靠它精准
            # 把下游救回来（decomposer.revive_after_success）。改文案时只剩一处。
            for task in blocked:
                db.x(
                    "UPDATE tasks SET status='Failed', error=?, updated_at=? WHERE id=? AND status='Blocked'",
                    (decomposer.CASCADE_FAIL, db.now(), task["id"]),
                )
                task["status"] = "Failed"
                bus.publish(
                    "task.failed",
                    f"失败「{task['title']}」：上游任务失败，依赖无法满足",
                    project_id=project_id,
                    task_id=task["id"],
                    actor="Orchestrator",
                    level="error",
                )
            bus.publish(
                "project.stalled",
                f"项目无法继续：{len(blocked)} 个任务因上游失败永久阻塞，已收敛收尾",
                project_id=project_id,
                actor="Orchestrator",
                level="error",
            )
            self._finish_project(project, tasks)
            return

        # 预算预警：达到阈值（默认 80%）但还没耗尽时只提示、不打断。
        # 幂等键带 project_id + 阈值档位，每个项目每个阈值只提醒一次，
        # 否则调度器每 tick 都会推一条，把事件流刷爆。
        gate = quota.check(project_id)
        if gate["warning"]:
            warn_key = f"quota.warn:{project_id}:{gate['warn_ratio']}"
            bus.publish(
                "quota.warning",
                f"预算预警：已用 {gate['spent']}/{gate['budget']} token "
                f"（{gate['warn_ratio'] * 100:.0f}% 阈值），可继续但请留意成本",
                project_id=project_id, actor="Quota Guard", level="warn",
                idempotency_key=warn_key,
                payload={"spent": gate["spent"], "budget": gate["budget"],
                         "ratio": gate["warn_ratio"], "cost_usd": gate["cost_usd"]},
            )
        # 预算熔断：超出 token 配额的项目暂停，不继续烧钱
        if gate["exhausted"]:
            db.x("UPDATE projects SET status='Paused', paused_reason=?, updated_at=? WHERE id=?",
                 (f"token 预算耗尽（{gate['spent']}/{gate['budget']}）", db.now(), project_id))
            bus.publish("project.paused", f"项目因超出 token 预算暂停：{gate['spent']}/{gate['budget']}",
                        project_id=project_id, actor="Quota Guard", level="warn")
            return

        # 只有「真的有活可派」时才把 Planning 推到 Running。
        # 如果池子里只有那条等主 Agent 领取的规划任务，说明拆解还没回来，
        # 项目应当停在 Planning —— 提前标 Running 会让界面显示"运行中"
        # 但任务列表是空的，看起来像卡死了。
        has_real_work = any(
            not (db.jloads(t.get("meta"), {}) or {}).get("plan_phase")
            and t.get("status") not in config.TERMINAL_STATES
            for t in tasks
        )
        if has_real_work:
            db.x("UPDATE projects SET status='Running', updated_at=? WHERE id=? AND status='Planning'",
                 (db.now(), project_id))

        edges = dagmod.build_edges(
            db.q(
                "SELECT task_id, depends_on FROM task_edges WHERE task_id IN (SELECT id FROM tasks WHERE project_id=?)",
                (project_id,),
            )
        )
        ready = dagmod.ready_ids(tasks, edges)
        capacity = self._executor_size - len(self._inflight)
        # 单项目并行上限：防止一个项目吃满全部 worker 槽位
        project_parallel = db.setting_int("orchestrator.project_max_parallel", 3)
        busy_in_project = sum(1 for t in tasks if t["status"] in ("Assigned", "Running"))
        capacity = min(capacity, max(0, project_parallel - busy_in_project))
        if capacity <= 0:
            return
        by_id = {t["id"]: t for t in tasks}
        # 退避：上一轮没找到 Agent 的任务，至少等 1.5s 再试，避免空转。
        #
        # ⚠️ 这里只认 retry_after，**不再要求 no_agent / rate_limited 同时存在**。
        # 早先那个条件让「端点冷却」「失败后自动重发」写进去的未来时间戳完全失效：
        # `_handle_failure` 会先把 no_agent 弹掉再写 retry_after，两个标记永远凑不齐，
        # 于是冷却形同不存在，失败任务下一 tick 立刻又打同一个端点。
        # 语义统一成一条：retry_after 是「这个时间点之前别碰我」。
        runnable: list[str] = []
        for tid in ready:
            meta = db.jloads(by_id[tid].get("meta"), {})
            # 主 Agent 引导（steer）任务只交给拉取型主 Agent 的桥领：
            # 推模式不带对话历史与编排上下文，抢走就等于把引导当普通任务派了。
            # http 型主 Agent 没有桥，post() 不会打这个标记，仍走推模式。
            if meta.get("steer") and meta.get("steer_skip_push"):
                continue
            if meta.get("retry_after"):
                try:
                    last = datetime.fromisoformat(str(meta.get("retry_after")))
                    if (datetime.now(last.tzinfo) - last).total_seconds() < 1.5:
                        continue
                except (TypeError, ValueError):
                    pass
            runnable.append(tid)
        # 优先级：priority 越大越先执行
        runnable.sort(key=lambda tid: by_id[tid]["priority"], reverse=True)
        for task_id in runnable[:capacity]:
            self._dispatch(by_id[task_id], project)

    def _no_agent_reason(self, task: dict) -> str:
        """派不出去时，给一句能直接照做的原因，而不是笼统的「暂无可用 Agent」。

        三种情况用户要做的动作完全不同：
        - 一个 Agent 都没加 → 去 Agent 池添加
        - 有 Agent 但没设主 Agent → 去设主 Agent（元任务没人接）
        - 有 Agent 但都不具备该能力/都离线 → 补能力或等上线
        """
        agents = registry.list_agents()
        if not agents:
            return "还没有添加任何 Agent，请先到「Agent 池」添加一个"
        online = [a for a in agents if a["status"] in registry.ONLINE_STATES]
        if not online:
            return f"{len(agents)} 个 Agent 全部离线，请检查它们的状态"
        capability = task.get("capability") or ""
        if registry.is_meta_task(task) and not registry.get_master():
            return (f"该任务是元任务（{capability}），但还没有指定主 Agent —— "
                    f"请到「Agent 池」把某个 Agent 设为主 Agent")
        if registry.is_meta_task(task):
            m = registry.get_master()
            # 拉取型主 Agent（dsh / WorkBuddy 桥）只能自己来 claim。
            # 这不是「派不出去」，是「等它来拿」—— 说清楚，别让用户以为坏了。
            if registry.is_pull_agent(m) and m["status"] in registry.ONLINE_STATES:
                return (f"元任务由拉取型主 Agent「{m['name']}」领取，正在等它 claim"
                        f"（桥没在跑就会一直等）")
            return (f"元任务只会派给主 Agent，当前主 Agent「{(m or {}).get('name', '-')}」"
                    f"不可用（离线或并发已满）")
        # ---- 按「真实可派性」逐层归因，不要一句「都在忙」了事 ----
        # 这里必须把几种互斥原因分开说，因为用户要做的动作完全不同：
        #   1. 能力不符 / 边界不够  → 改 Agent 配置或加终端
        #   2. 是拉取型            → 等它 claim，什么都不用做
        #   3. 并发已满            → 等一会儿，或调大并发
        #   4. 都没有（在线但被排除）→ 看具体名单
        # 早期只判断 can_serve，把「accept 边界挡掉」也归成「都在忙」——
        # 官网上那张自评估截图就是这么来的：需要 exec 的端口扫描扫不动，
        # 提示说 4 个 Agent 都在忙，而实际没有一个终端有 exec 权限。
        need = str((task.get("payload") or {}).get("needs") or "")
        # 2026-11-12 起不再判断「能力标签够不够」：在线 Agent 一律可服务，
        # 归谁由主 Agent 的匹配结果决定，这里只按状态 / 边界 / 并发归因。
        capable = list(online)
        if not capable:
            return "当前没有在线的 Agent，请到 Agent 池检查终端状态"
        # 逐个过滤：拉取型 / accept 边界 / 并发
        blocked_wait: list[str] = []
        blocked_boundary: list[str] = []
        blocked_busy: list[str] = []
        usable: list[str] = []
        for a in capable:
            # 拉取型不是「派不出去」——平台推不动它，它自己来领是正常路径。
            # 归到别的桶里会误导用户去改配置，而其实什么都不用做。
            if registry.is_pull_agent(a):
                blocked_wait.append(a["name"])
                continue
            if need and not registry.accepts_action(a, need_action=need):
                acc = "/".join((a.get("meta") or {}).get("accept") or []) or "未声明"
                blocked_boundary.append(f"{a['name']}（边界 {acc}，不够 {need}）")
                continue
            if int(a.get("capacity_left") or 0) <= 0:
                blocked_busy.append(a["name"])
                continue
            usable.append(a["name"])
        if blocked_wait:
            return (f"等待 {'、'.join(blocked_wait)} 领取（拉取型 Agent，由它自己 claim，无需手动操作）")
        if usable:
            # 走到这里说明评分环节把它们判了 0 分，但硬条件都满足 —— 真异常，如实说。
            return f"暂时没有空闲的 Agent 能接（{'、'.join(usable)} 可用但本轮未匹配）"
        parts: list[str] = []
        if blocked_boundary:
            parts.append(f"终端权限不够：{'、'.join(blocked_boundary)}")
        if blocked_busy:
            parts.append(f"并发已满：{'、'.join(blocked_busy)}")
        if not parts:
            return f"暂时没有空闲的 Agent 能接（{len(capable)} 个具备能力但都在忙）"
        return "；".join(parts) + "。请换一个有相应权限的终端，或调整它的边界"

    def _pull_waiters(self, task: dict) -> list[dict]:
        """在线、能力够、边界够的**拉取型** Agent，以及它们当前忙不忙。

        为什么必须单独认这一类
        --------------
        `registry.candidates()` 对拉取型 Agent 一律给 0 分 —— 平台没有它们的
        可推地址，推不动。于是 `master.route()` 必然返回 None，`_dispatch`
        一头栽进「没有 Agent」分支：发一条 agent.none 告警，等满 120 秒判失败，
        下游任务跟着「上游失败，依赖无法满足」级联全灭。

        可桥其实在线、能力也够，下一轮 claim（默认 1s 一次）就会把任务领走。
        2026-11-09 实测：4 个桥全在线，两个任务因为这条被判死，
        界面上写着「Claude Review、Claude Code、pi Agent 可用但本轮未匹配」。

        所以「有拉取型 Agent 在线且能接」= **正常等待领取**，不是派不出去，
        120 秒的等待上限对它不成立。

        ⚠️ **不过滤并发**：拉取型终端的活动辄跑 5–10 分钟，等到槽位腾出来是常态。
        按并发过滤会让「都在忙」退回成「超过 120s 判失败」——
        正是这条误判最初的样子。
        """
        capability = str(task.get("capability") or "")
        need = str((task.get("payload") or {}).get("needs") or "")
        waiters: list[dict] = []
        for agent in registry.list_agents():
            if not registry.is_pull_agent(agent):
                continue
            if agent.get("status") not in registry.ONLINE_STATES:
                continue
            if not registry.accepts_action(agent, need_action=need):
                continue
            waiters.append({
                "id": agent["id"],
                "name": agent["name"],
                "busy": int(agent.get("capacity_left") or 0) <= 0,
            })
        return waiters


    def _is_permanently_blocked(self, task: dict) -> bool:
        """这个任务的「派不出去」是不是结构性缺配置（重试也没用）。

        元任务在没有主 Agent 时是结构性缺失：不管等多久都不会有人来接，
        让它空等 120 秒再报超时，只会让用户以为平台卡了。
        这种情况直接判失败并给结论，用户补上主 Agent 后可以手动重新排队。

        ⚠️ 主 Agent 是**拉取型**时不判死：它不是「没有人」，是「要等它来 claim」。
        桥可能只是还没起来，判死会误伤。
        """
        if not registry.is_meta_task(task):
            return False
        master = registry.get_master()
        if not master:
            return True
        return False

    def _settle_plan(self, task: dict, execution: dict, result: dict) -> dict:
        """主 Agent 交回拆解结果：解析 JSON 计划 → 落库成子任务 → 项目转 Running。

        这条路径和普通任务完全不同，所以单独处理：
        - 普通任务：审查产出质量 → 标 Completed；
        - 规划任务：**校验计划结构** → 生成子任务 → 删掉规划任务本身。

        失败时不做「判任务失败」这种粗暴处理，而是把错误回给主 Agent 重试：
        模型偶尔会漏掉 JSON 围栏或写错依赖，重试一次往往就好了。
        """
        from .master import agent_plan, planner

        project = db.q1("SELECT * FROM projects WHERE id=?", (task["project_id"],))
        if not project:
            return {"ok": False, "error": "项目不存在"}
        project["targets"] = db.jloads(project.get("targets"), [])
        agent = registry.get_agent(task.get("agent_id") or "") or {"id": "", "name": "主 Agent"}
        roster = agent_plan.describe_roster(registry.list_agents(), agent.get("id") or "")

        output = str(result.get("output") or "")
        task_meta = db.jloads(task.get("meta"), {}) or {}
        plan_round = int(task_meta.get("round") or 1)
        # 原子抢占规划执行记录，防止并发上报同一 planning execution 落库两批任务
        claimed_exec = db.x(
            "UPDATE executions SET status='Reviewing' WHERE id=? AND status='Running'",
            (execution["id"],),
        )
        if claimed_exec != 1:
            return {"ok": False, "error": "规划结果正在结算或已结束"}
        plan = (agent_plan.parse(output, roster, registry.list_agents(), allow_empty=plan_round >= 2)
                if result.get("ok") is not False else None)
        latency = int(execution.get("latency_ms") or 0)

        if not plan:
            # 解析不出计划：把这次执行记为失败，交给重试机制。
            reason = str(result.get("error") or result.get("output") or "")[:400]
            if result.get("ok") is False:
                reason = f"主 Agent 执行失败：{reason}"
            else:
                reason = f"主 Agent 没有返回可解析的 JSON 计划（回复前 200 字：{output[:200]}）"
            db.x(
                "UPDATE executions SET status='Failed', finished_at=?, error=? WHERE id=?",
                (db.now(), reason, execution["id"]),
            )
            # 规划也要钱：主 Agent 拆解一次同样烧 token，只是这条路径上
            # 执行记录随后不会被删（失败保留），所以照常记一笔。
            self._record_usage(task, execution["id"], result)
            db.x("UPDATE tasks SET output=?, error=? WHERE id=?",
                 (output[:4000], reason, task["id"]))
            self._handle_failure(task, reason, agent_id=agent.get("id") or None)
            return {"ok": False, "error": reason}

        if plan.get("round_done"):
            # 目标驱动循环的收尾出口：主 Agent 判定无需下一轮。
            # 规划任务自毁，项目推回 Running —— 下一轮 tick 看到无待办任务
            # 会走正常收尾（出报告、project.finished），轮次计数已达标不会再续。
            db.x(
                "UPDATE executions SET status='Succeeded', finished_at=?, latency_ms=?, output=? WHERE id=?",
                (db.now(), latency, plan.get("summary") or "主 Agent 判定目标已达成", execution["id"]),
            )
            self._record_usage(task, execution["id"], result)
            db.x("DELETE FROM executions WHERE task_id=?", (task["id"],))
            db.x("DELETE FROM task_edges WHERE task_id=? OR depends_on=?", (task["id"], task["id"]))
            db.x("DELETE FROM tasks WHERE id=?", (task["id"],))
            self._inflight.discard(task["id"])
            db.set_setting(f"loop.done:{project['id']}", "1")
            db.x("UPDATE projects SET status='Running', updated_at=? WHERE id=? AND status='Planning'",
                 (db.now(), project["id"]))
            bus.publish(
                "loop.done",
                f"主 Agent 判定无需下一轮，项目进入收尾（共 {plan_round} 轮）：{plan.get('summary') or '目标已达成'}",
                project_id=project["id"],
                actor="Rabbit Master",
                payload={"round": plan_round, "summary": plan.get("summary") or ""},
            )
            return {"ok": True, "round_done": True}

        # 续轮计划做 key/title 隔离：apply_plan 会按标题就地复用已有任务，
        # 第二轮与第一轮同名会被吞掉；加 r{n}- 前缀后按全新任务落库，
        # 第一轮已完成任务原样保留。
        if plan_round >= 2:
            prefix = f"r{plan_round}-"
            for step in plan.get("steps") or []:
                step["key"] = prefix + str(step.get("key") or "")
                step["depends_on"] = [prefix + str(d) for d in (step.get("depends_on") or [])]
                if step.get("title") and not str(step["title"]).startswith(f"[第{plan_round}轮]"):
                    step["title"] = f"[第{plan_round}轮] {step['title']}"

        # 计划有效：先落库子任务，再收掉规划任务本身。
        # 顺序不能反 —— 先删规划任务再落库，一旦落库失败就既没任务也没记录。
        try:
            plan["intent"] = planner._classify(project.get("goal", ""))
            committed = master.plan_commit(project, plan)
        except Exception as exc:  # noqa: BLE001
            reason = f"主 Agent 给的计划无法落库：{type(exc).__name__}: {exc}"
            db.x("UPDATE executions SET status='Failed', finished_at=?, error=? WHERE id=?",
                 (db.now(), reason[:1000], execution["id"]))
            self._handle_failure(task, reason, agent_id=agent.get("id") or None)
            return {"ok": False, "error": reason}

        db.x(
            "UPDATE executions SET status='Succeeded', finished_at=?, latency_ms=?, output=? WHERE id=?",
            (db.now(), latency, (plan.get("summary") or "")[:4000], execution["id"]),
        )
        # 先记账再删记录：下面这条 DELETE 会连同这次执行一起清掉，
        # 但 llm_usage 是独立表 —— 规划烧掉的钱要留在项目总额里。
        self._record_usage(task, execution["id"], result)
        # 规划任务自毁：它的产物是那批子任务，留着只会占一个「已完成」的空卡片
        db.x("DELETE FROM executions WHERE task_id=?", (task["id"],))
        db.x("DELETE FROM task_edges WHERE task_id=? OR depends_on=?", (task["id"], task["id"]))
        db.x("DELETE FROM tasks WHERE id=?", (task["id"],))
        self._inflight.discard(task["id"])
        # 项目从「等计划」进入「能派活」。decomposer 把它写回 Planning，
        # 这里显式推到 Running，免得界面一直显示"规划中"。
        db.x(
            "UPDATE projects SET status='Running', updated_at=? WHERE id=? AND status='Planning'",
            (db.now(), project["id"]),
        )
        agent_plan.remember_plan(project["id"], plan)

        bus.publish(
            "plan.ready",
            f"主 Agent「{agent.get('name')}」完成整体分析与能力研判，拆出 {len(plan['steps'])} 个任务"
            + (f"，已指派给 {'、'.join(plan['assigned'])}" if plan.get("assigned") else "")
            + (f"；{len(plan['unresolved_assignments'])} 个指派找不到对应 Agent，留空由领取侧兜底"
               if plan.get("unresolved_assignments") else ""),
            project_id=project["id"],
            task_id=task["id"],
            actor=agent.get("name") or "主 Agent",
            payload={
                "steps": len(plan["steps"]),
                "assigned": plan.get("assigned") or [],
                "unresolved": plan.get("unresolved_assignments") or [],
                "summary": plan.get("summary") or "",
                "analysis": plan.get("analysis") or "",
                "agent_assessment": plan.get("agent_assessment") or [],
            },
        )
        return {"ok": True, "status": "Completed", "plan": True, "tasks": len(committed["task_ids"])}

    # -------- 派发 --------
    def _dispatch(self, task: dict, project: dict) -> None:
        # 模型复核（reviewgate）可能发起 LLM 网络调用，先于锁完成。
        # 持锁跨越网络调用会把整个派发通道冻住：tick 与 _kick 全部排队
        # 等这一次模型裁决；复核只是「要不要拦」的预判，真正的互斥仍是
        # 锁内原子抢占 UPDATE，放锁外不引入双执行。
        review = None
        fresh0 = db.load_task(task["id"])
        if fresh0 and fresh0["status"] in ("Ready", "Blocked") \
                and not (fresh0.get("meta") or {}).get("preassigned") \
                and not (fresh0.get("meta") or {}).get("await_children"):
            decision0 = security.evaluate(
                fresh0, project, approved=security.has_approved(project["id"], fresh0["id"], fresh0)
            )
            if decision0["allowed"] and reviewgate.enabled() \
                    and decision0["risk"] in ("active", "destructive"):
                review = reviewgate.review_and_log(
                    fresh0, action=fresh0.get("capability") or "execute",
                    reason=decision0.get("reason") or "",
                    violations=decision0.get("violations"), project=project,
                )
        with _LOCK:
            if task["id"] in self._inflight:
                return
            fresh = db.load_task(task["id"])
            if not fresh or fresh["status"] not in ("Ready", "Blocked"):
                return
            # 预指派任务只能由被指派者 claim，平台没有它的可推地址。
            # 但 steer 任务如果当前主 Agent 是 http 型（没有 steer_skip_push），仍允许走正常 push 派发。
            fresh_meta = fresh.get("meta") or {}
            if fresh_meta.get("plan_phase"):
                if self._plan_wait_expired(fresh):
                    self._handle_plan_failure(fresh, "主 Agent 长时间未领取拆解任务")
                return
            if fresh_meta.get("preassigned") and (fresh_meta.get("steer_skip_push") or not fresh_meta.get("steer")):
                return
            # 编排 lead 正在等分支回传： Blocked 不是"可派发"，是"挂起"。
            # 没有这个守卫，tick 会把等待中的 lead 重复派发一遍，
            # 子任务还没跑完它就先"汇总"了个寂寞。
            if (fresh.get("meta") or {}).get("await_children"):
                return
            decision = security.evaluate(
                fresh, project, approved=security.has_approved(project["id"], fresh["id"], fresh)
            )
            if not decision["allowed"]:
                if decision.get("rate_limited"):
                    meta = fresh.get("meta") or {}
                    meta["retry_after"] = db.now()
                    meta["rate_limited"] = True
                    db.x("UPDATE tasks SET status='Ready', meta=?, error=?, updated_at=? WHERE id=?",
                         (db.jdumps(meta), decision["reason"], db.now(), fresh["id"]))
                    bus.publish("task.rate_limited", f"「{fresh['title']}」触发速率限制，稍后重试",
                                project_id=project["id"], task_id=fresh["id"],
                                actor="Policy Guard", level="warn", payload={"violations": decision.get("violations")})
                    return
                if decision["need_approval"]:
                    security.request_approval(
                        project["id"], task_id=fresh["id"], action=fresh.get("capability") or "execute",
                        risk=decision["risk"], reason=decision["reason"],
                        violations=decision.get("violations"), task=fresh,
                    )
                    db.x("UPDATE tasks SET status='Waiting Approval', updated_at=? WHERE id=?", (db.now(), fresh["id"]))
                    bus.publish(
                        "task.waiting_approval",
                        f"「{fresh['title']}」等待审批：{decision['reason']}",
                        project_id=project["id"],
                        task_id=fresh["id"],
                        actor="Security Center",
                        level="warn",
                    )
                else:
                    db.x(
                        "UPDATE tasks SET status='Failed', error=?, updated_at=? WHERE id=?",
                        (decision["reason"], db.now(), fresh["id"]),
                    )
                    bus.publish(
                        "task.blocked",
                        f"「{fresh['title']}」被安全策略拒绝：{decision['reason']}",
                        project_id=project["id"],
                        task_id=fresh["id"],
                        actor="Security Center",
                        level="error",
                    )
                return

            # ---- 模型复核----
            # 规则闸只认黑白名单/网段/端口/限速，规则没覆盖到的动作它管不了。
            # 开启复核后，主动动作在派发前先问一次模型：这一步该不该做？
            #
            # 复核的裁决是**三态**（allow/ask/deny），ask 走人工审批 ——
            # 模型拿不准的时候，交给人，不自己拍板。
            # 拿不到有效裁决一律拒绝（fail-closed，见 reviewgate.parse_verdict）。
            # 复核本身已在锁外完成（见方法开头），这里只应用裁决。
            if review is not None:
                v_decision = review.get("decision")
                if v_decision == reviewgate.DENY:
                    db.x(
                        "UPDATE tasks SET status='Failed', error=?, updated_at=? WHERE id=?",
                        (f"复核拒绝：{review.get('comment') or '（无说明）'}", db.now(), fresh["id"]),
                    )
                    bus.publish(
                        "task.review_denied",
                        f"「{fresh['title']}」被复核拒绝：{(review.get('comment') or '')[:120]}",
                        project_id=project["id"], task_id=fresh["id"],
                        actor="Security Reviewer", level="error",
                        payload={"verdict_id": review.get("verdict_id"), "decision": v_decision},
                    )
                    return
                if v_decision == reviewgate.ASK:
                    security.request_approval(
                        project["id"], task_id=fresh["id"],
                        action=fresh.get("capability") or "execute",
                        risk=decision["risk"],
                        reason=f"复核要求人工确认：{review.get('comment') or ''}",
                        violations=decision.get("violations"), task=fresh,
                    )
                    db.x("UPDATE tasks SET status='Waiting Approval', updated_at=? WHERE id=?",
                         (db.now(), fresh["id"]))
                    bus.publish(
                        "task.waiting_approval",
                        f"「{fresh['title']}」复核要求人工确认：{(review.get('comment') or '')[:100]}",
                        project_id=project["id"], task_id=fresh["id"],
                        actor="Security Reviewer", level="warn",
                        payload={"verdict_id": review.get("verdict_id")},
                    )
                    return

            tried = self._tried.setdefault(fresh["id"], [])
            # 先算一遍「有没有拉取型能接」，再决定路由失败时要不要广播。
            # 有在线拉取型时 `route()` 必然返回 None（平台推不动它们），
            # 它内部那条 agent.none「没有可用 Agent 执行…」就是误报 ——
            # 正是用户看到的「显示可用但未分配」。
            pull_waiters = self._pull_waiters(fresh)
            match = master.route(fresh, exclude=tried, announce=not pull_waiters)
            if not match:
                meta = fresh.get("meta") or {}
                # 结构性缺配置（元任务但没有主 Agent）：等下去没意义，直接判失败。
                # 必须排在「等拉取型领取」之前 —— 没人接的元任务不因为池子里
                # 有别的桥在线就变得有人接，等下去只是把死结拖长。
                # 用户补上主 Agent 后可以在任务详情里手动「重新排队」。
                if self._is_permanently_blocked(fresh):
                    reason = self._no_agent_reason(fresh)
                    meta["no_agent"] = True
                    meta["no_agent_since"] = db.now()
                    db.x("UPDATE tasks SET status='Failed', error=?, meta=?, updated_at=? WHERE id=?",
                         (reason, db.jdumps(meta), db.now(), fresh["id"]))
                    bus.publish(
                        "task.failed",
                        f"「{fresh['title']}」无法执行：{reason}",
                        project_id=project["id"],
                        task_id=fresh["id"],
                        actor="Orchestrator",
                        level="error",
                        payload={"reason": reason, "structural": True},
                    )
                    return
                # ---- 拉取型：不是「派不出去」，是「等它来领」----
                # 必须放在任何判死逻辑之前：平台推不动拉取型 Agent（没有可 POST
                # 的地址），但它默认 1s 一轮 claim，任务马上就会被拿走。
                # 按「没有 Agent」处理会让 120s 后判失败，下游跟着级联阻塞 ——
                # 一整批活还没开始就全没了。
                waiters = pull_waiters
                if waiters:
                    free = [w["name"] for w in waiters if not w["busy"]]
                    names = "、".join(w["name"] for w in waiters)
                    reason = (
                        f"等待 {names} 领取（拉取型 Agent，由它自己 claim，无需手动操作）"
                        if free else
                        f"等待 {names} 领取（拉取型 Agent，当前并发已满，腾出槽位后自动 claim）"
                    )
                    # 清掉上一次可能残留的「没 Agent」标记：这两种状态互斥，
                    # 留着 no_agent 会让看板继续显示告警，也会让下面的退避误判。
                    meta.pop("no_agent", None)
                    meta.pop("no_agent_since", None)
                    meta["waiting_claim"] = True
                    # 1.5s 退避（_tick_project 会读 retry_after）：拉取型常态等待，
                    # 不必每 0.4s 重算一遍评分。
                    meta["retry_after"] = db.now()
                    db.x("UPDATE tasks SET status='Ready', meta=?, error=?, updated_at=? WHERE id=?",
                         (db.jdumps(meta), reason, db.now(), fresh["id"]))
                    # 这是一条常态事件，用 info 而非 warn —— 每 30s 一条，
                    # 让用户知道「有桥在线、正在等它领」，而不是反复报错刷屏。
                    last = self._claim_events.get(fresh["id"], 0)
                    if time.time() - last > 30:
                        self._claim_events[fresh["id"]] = time.time()
                        bus.publish(
                            "agent.waiting",
                            f"「{fresh['title']}」等 {names} 来领取" + ("（并发已满）" if not free else ""),
                            project_id=project["id"],
                            task_id=fresh["id"],
                            actor="Orchestrator",
                            level="info",
                            payload={"waiters": [w["name"] for w in waiters],
                                     "free": free, "reason": reason},
                        )
                    return

                # 没有可用 Agent：保持 Ready，记录退避时间，避免每 tick 刷事件
                if not meta.get("no_agent_since"):
                    meta["no_agent_since"] = db.now()
                meta["retry_after"] = db.now()
                meta["no_agent"] = True
                reason = self._no_agent_reason(fresh)
                # 长时间等不到 Agent 视为不可完成，避免项目永久悬挂
                waited = 0.0
                try:
                    since = datetime.fromisoformat(str(meta["no_agent_since"]))
                    waited = (datetime.now(since.tzinfo) - since).total_seconds()
                except (TypeError, ValueError):
                    pass
                # 等可用 Agent 的上限：默认 600s。以前写死 120s ——
                # 两个执行者都在跑长任务时，排在后面的任务会被判「等不到 Agent」，
                # 明明只要再等一轮就有人接。现在只作为「别无限悬挂」的兜底。
                wait_limit = max(60, db.setting_int("orchestrator.no_agent_wait", 600))
                if waited > wait_limit:
                    db.x("UPDATE tasks SET status='Failed', error=?, meta=?, updated_at=? WHERE id=?",
                         (f"等待可用 Agent 超时（>{wait_limit}s）：{reason}", db.jdumps(meta), db.now(), fresh["id"]))
                    bus.publish("task.failed", f"「{fresh['title']}」等待可用 Agent 超时：{reason}",
                                project_id=project["id"], task_id=fresh["id"],
                                actor="Orchestrator", level="error")
                    return
                db.x("UPDATE tasks SET status='Ready', meta=?, error=?, updated_at=? WHERE id=?",
                     (db.jdumps(meta), reason, db.now(), fresh["id"]))
                last = self._none_events.get(fresh["id"], 0)
                if time.time() - last > 6:
                    self._none_events[fresh["id"]] = time.time()
                    bus.publish(
                        "agent.none",
                        f"「{fresh['title']}」派不出去：{reason}",
                        project_id=project["id"],
                        task_id=fresh["id"],
                        actor="Orchestrator",
                        level="warn",
                        payload={"exhausted": tried, "reason": reason},
                    )
                return

            agent = match["agent"]
            attempt = int(fresh.get("attempts") or 0) + 1
            meta = fresh.get("meta") or {}
            for flag in ("no_agent", "no_agent_since", "retry_after", "rate_limited", "waiting_claim"):
                meta.pop(flag, None)
            # 编排身份：这个任务是不是某条 lead 派生的分支，或者自己已经派生过分支。
            # 派发时写进 meta，settle 的「延迟回传」判定只认这两个标记 ——
            # 否则任何普通任务都会被误判成 lead，白白挂起一轮。
            if fresh.get("parent_task"):
                meta["is_branch"] = True
            if meta.get("children"):
                meta["is_lead"] = True
            if self._executor is None or not self._running:
                # 调度器未起或已停止：在抢占 DB 之前直接返回，不残留 Assigned 与 _inflight
                raise RuntimeError("调度器未启动，无法派发执行")
            execution_id = db.new_id("ex")
            # 原子抢占：先把任务从 Ready/Blocked 抢到 Assigned，再插执行记录。
            # 以前这里是无条件 UPDATE —— 在 SELECT 与 UPDATE 之间，拉取型 Worker
            # 可能已经用条件 UPDATE 抢走了同一个任务，于是同一任务出现两条
            # Running 执行、被两个执行者各跑一遍。两个入口必须用同一种抢占语义。
            with db.tx() as c:
                cur = c.execute(
                    "UPDATE tasks SET status='Assigned', agent_id=?, attempts=?, meta=?, error='', "
                    "current_execution_id=?, updated_at=? WHERE id=? AND status IN ('Ready','Blocked')",
                    (agent["id"], attempt, db.jdumps(meta), execution_id, db.now(), fresh["id"]),
                )
                if cur.rowcount != 1:
                    return
                c.execute(
                    "INSERT INTO executions(id, task_id, project_id, agent_id, attempt, status, started_at, "
                    "latency_ms, output, error, meta) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (execution_id, fresh["id"], project["id"], agent["id"], attempt, "Running", db.now(), 0, "", "",
                     db.jdumps({"score": match["score"], "parts": match["parts"]})),
                )
            self._inflight.add(fresh["id"])
            bus.publish(
                "task.assigned",
                f"派发「{fresh['title']}」→ {agent['name']}（第 {attempt} 次）",
                project_id=project["id"],
                task_id=fresh["id"],
                actor="Orchestrator",
                payload={"agent_id": agent["id"], "agent_name": agent["name"], "execution_id": execution_id,
                         "score": match["score"], "attempt": attempt},
            )
            fresh["agent_id"] = agent["id"]
            fresh["attempts"] = attempt
            try:
                self._executor.submit(self._execute, dict(fresh), dict(agent), execution_id, dict(project))
            except Exception:
                self._inflight.discard(fresh["id"])
                raise

    # -------- 执行 --------
    def _branch_roster(self, exclude_agent_id: str = "") -> list[dict]:
        """在线执行终端的精简花名册（供 lead 分工用）。

        与主 Agent 规划时看到的是同一份客观档案（accept 边界 + 自然语言
        能力自述 + 战绩 + 并发），只是精简版；不含主 Agent，也不含调用者自己。
        2026-11-12 起不再输出任何能力/技能标签。
        """
        roster: list[dict] = []
        for agent in registry.list_agents():
            if agent["id"] == exclude_agent_id:
                continue
            if (agent.get("role") or "worker") == "master":
                continue
            if agent.get("status") not in registry.ONLINE_STATES:
                continue
            meta = agent.get("meta") or {}
            perf = registry.performance(agent["id"])
            roster.append({
                "name": agent["name"],
                "kind": agent.get("kind") or "",
                "accept": meta.get("accept") or ["不限"],
                "strengths": meta.get("strengths") or "",
                "max_concurrency": agent.get("max_concurrency") or 1,
                "recent": perf.get("recent") or 0,
                "success_rate": perf.get("success_rate"),
            })
        return roster[:8]

    def _context(self, task: dict) -> dict:
        """组装执行上下文：上游产出 + 本任务的结构化契约。

        上游产出是「别人已经查出来什么」，结构化契约是「你这一份要交什么、
        什么算做完、不能碰什么」。两者合起来才是子 Agent 需要的完整输入上下文 ——
        只给上游不给验收标准，Agent 不知道做到什么程度；
        只给契约不给上游，Agent 会重复劳动。
        """
        deps = [r["depends_on"] for r in db.q("SELECT depends_on FROM task_edges WHERE task_id=?", (task["id"],))]
        upstream: list[dict] = []
        for dep_id in deps:
            parent = db.q1("SELECT * FROM tasks WHERE id=?", (dep_id,))
            if not parent or parent["status"] != "Completed":
                continue
            data = db.jloads(parent.get("output_data"), {})
            item_findings = (data or {}).get("findings") or []
            raw_output = _strip_findings_fence(
                parent.get("output") or "",
                has_findings=bool(item_findings),
            )
            upstream.append(
                {
                    "title": parent["title"],
                    "capability": parent.get("capability"),
                    "output": _trim_upstream(raw_output),
                    "data": _trim_upstream_data(data),
                    "findings": item_findings,
                    "deliverable": parent.get("deliverable") or "",
                }
            )
        constraints = db.jloads(task.get("constraints"), []) or []
        context = {
            "upstream": upstream,
            "project_id": task["project_id"],
            "contract": {
                "objective": task.get("objective") or task.get("title") or "",
                "deliverable": task.get("deliverable") or "",
                "acceptance": task.get("acceptance") or "",
                "constraints": constraints,
            },
        }
        # 主 Agent 的分析产物随任务送达执行者：它需要知道整体意图，
        # 以及「为什么这一步交给它」。推模式走这里，拉取型桥由 payload 注入。
        plan_payload = task.get("payload")
        if not isinstance(plan_payload, dict):
            plan_payload = db.jloads(plan_payload, {}) or {}
        for extra_key in ("plan_analysis", "agent_assessment", "match_reason"):
            if plan_payload.get(extra_key):
                context[extra_key] = plan_payload[extra_key]
        # 主 Agent 的分析产物是「给人看的长文」：原样塞进每个任务的上下文会让
        # 几十个子任务各背一份全量分析。保留分析结论（截到 1500 字）；
        # 能力研判超过 1600 字节时只留 name/assessment（去掉长 sources）。
        if isinstance(context.get("plan_analysis"), str):
            context["plan_analysis"] = context["plan_analysis"][:1500]
        assessment = context.get("agent_assessment")
        if isinstance(assessment, list):
            try:
                oversized = len(db.jdumps(assessment)) > 1600
            except (TypeError, ValueError):
                oversized = True
            if oversized:
                context["agent_assessment"] = [
                    {"name": str(x.get("name") or ""),
                     "assessment": str(x.get("assessment") or "")[:160]}
                    for x in assessment[:12] if isinstance(x, dict)
                ]
        # ---- 相关过程线索----
        # 上游产出只覆盖「显式依赖的那几条任务」。但很多有价值的观察
        # （某个报错、某段响应、某个隐藏参数）出现在**别的**任务的执行过程里，
        # 从没被写成正式结论 —— 不给它，后到的 Agent 会把同样的探测重做一遍。
        #
        # 这里按任务目标与描述做关键字检索，把同项目其他执行者的命中片段
        # 作为线索附在上下文里。注意边界：只读、只给线索、不给结论，
        # 执行者仍只做自己领到的活（traces.search 自动排除本任务）。
        try:
            hints = traces.for_context(
                task["project_id"],
                task["id"],
                " ".join([
                    str(task.get("objective") or ""),
                    str(task.get("title") or ""),
                    str(task.get("description") or "")[:200],
                ]),
                limit=4,
            )
            if hints:
                context["related_traces"] = hints
        except Exception:  # noqa: BLE001 - 线索是尽力而为，取不到不影响执行
            pass
        # ---- 渗透上下文----
        meta = task.get("meta") or {}
        project_row = db.q1("SELECT roe, credentials FROM projects WHERE id=?", (task["project_id"],))
        roe = str((project_row or {}).get("roe") or "").strip()
        if roe:
            # ROE 是软约束层：随每个任务的上下文走；security.in_scope 是硬校验，两者并存。
            context["roe"] = roe
        if not registry.is_meta_task(task):
            # per-engagement 凭据只注入本项目的非元任务（汇总任务不需要口令）。
            creds = db.jloads((project_row or {}).get("credentials"), {})
            if isinstance(creds, dict) and creds:
                context["credentials"] = {
                    str(k): (v.get("value") if isinstance(v, dict) else v)
                    for k, v in creds.items()
                }
        # 自由模式：平台不规定「怎么测」。方法论 / 工具准则属于方法指令，
        # 交给主 Agent 与执行者自己判断；ROE、上游结论、过程线索、历史经验、
        # 凭据是情报，照常送达。想恢复按能力注入 playbook 就设 agent.freedom=false。
        freedom = str(db.get_setting("agent.freedom", "true")).strip().lower() not in ("0", "false", "no", "off")
        if not freedom:
            guideline = runtimes.TOOL_GUIDELINES.get(str(task.get("capability") or ""))
            if guideline:
                context["tool_guidelines"] = guideline
            # skills.inject.mode=index 时只注入「摘要 + 参考文件索引」，
            # 省掉每单 2 万字的 SKILL.md 输入；默认 full（方法论全文）。
            playbook = skills.for_capability(
                str(task.get("capability") or ""),
                mode=db.get_setting("skills.inject.mode", "full") or "full",
            )
            if playbook:
                # 方法论可以长，但不能无限长：外部 CLI 的上下文窗口是有限的，
                # 把 12 万字的参考资料灌进去只会把任务本身挤掉。
                limit = 32000
                context["playbook"] = (
                    playbook if len(playbook) <= limit
                    else playbook[:limit] + f"\n…（playbook 另有 {len(playbook) - limit} 字未显示）"
                )
        # ---- 历史经验（跨项目沉淀）----
        # 以前 memory.retrieve 定义了却没人调用，记忆是「只写不读」的死数据；
        # 于是每一轮项目都从零开始，能力不累积。这里把它接回执行上下文。
        try:
            experience = memory.retrieve(
                " ".join([
                    str(task.get("objective") or ""),
                    str(task.get("title") or ""),
                    str(task.get("capability") or ""),
                ]),
                project_id=task.get("project_id") or "",
                limit=5,
                capability=str(task.get("capability") or ""),
            )
            if experience:
                context["memories"] = [
                    {"title": item.get("title") or "", "content": item.get("content") or ""}
                    for item in experience
                ]
        except Exception:  # noqa: BLE001 - 记忆是增强信息，取不到不影响执行
            pass
        # 编排 brief：让 lead（以及分支）知道自己在任务树里的位置和下一步动作。
        # 这是给外部 Agent 的"作业指导"，不改任务本身的数据。
        orch_api = {
            "create_child": "POST /api/tasks/{task_id}/children {goal, capability?, title?, executor?}",
            "list_children": "GET /api/tasks/{task_id}/children",
            "message": "POST /api/tasks/{task_id}/message {text}",
            "gate": "POST /api/tasks/{task_id}/gate {gate: continue|stop}",
        }
        if meta.get("is_lead") or meta.get("children"):
            context["orchestration"] = {
                "role": "lead",
                "children": list(meta.get("children") or []),
                "awaiting_children": bool(meta.get("await_children")),
                "child_gate": meta.get("child_gate") or "continue",
                "roster": self._branch_roster(task.get("agent_id") or ""),
                "api": orch_api,
                "brief": (
                    "你是这条任务树的 lead：需要并行验证/取证时，用 create_child 派生自包含的子任务"
                    "（目标、约束、验收标准都要写进 goal）；按花名册里各终端的擅长领域与可执行边界"
                    "选 executor（只读终端不要派需要执行命令的分支）；子任务全部到终态后平台会把结果"
                    "作为「分支回传」重新派给你，届时先核对交付物再汇总，不要自动重试失败分支。"
                ),
            }
        elif meta.get("is_branch") or task.get("parent_task"):
            context["orchestration"] = {
                "role": "branch",
                "parent_task": task.get("parent_task") or "",
                "brief": "你是 lead 派生的分支：只完成本任务范围内的取证，结论要能溯源；"
                         "不要在分支里再派生子任务（平台上限会拒绝）。",
            }
        elif str(task.get("capability") or "") in ("agent_task", "vuln_probe", "exploit", "analysis"):
            # 潜力 lead：一个普通执行任务在「有同伴在线」时也应该知道**可以**派分支。
            # 以前只有 meta.is_lead 才注入编排 API，而 is_lead 要等它先派过一次子任务
            # 才会被写上 —— 鸡生蛋问题：Agent 不知道有 create_child，就永远不会用。
            roster = self._branch_roster(task.get("agent_id") or "")
            if roster:
                context["orchestration"] = {
                    "role": "executor",
                    "children": [],
                    "awaiting_children": False,
                    "child_gate": "continue",
                    "roster": roster,
                    "api": orch_api,
                    "brief": (
                        "你可以派生分支（可选）：当同一个漏洞有多个入口要并行验证、"
                        "或需要第二个人独立复核时，用 create_child 派生自包含子任务；"
                        "不需要就一次做完 —— 派生有硬上限，且本任务会等分支回传后才收尾。"
                        "花名册是当前在线的执行终端，按擅长领域与可执行边界选 executor。"
                    ),
                }
        # 分支回传：lead 第二次被派发时，把子任务结果以固定纪律开头塞进上游。
        child_results = meta.get("children_results") or []
        if child_results:
            child_findings: list[dict] = []
            lines = [ORCH_RETURN_PREAMBLE, ""]
            for item in child_results:
                status = item.get("status") or "unknown"
                lines.append(f"### 分支「{item.get('title')}」—— {status}")
                branch_findings = item.get("findings") or []
                body = _strip_findings_fence(
                    str(item.get("output") or "").strip(),
                    has_findings=bool(branch_findings),
                ).strip()
                if item.get("error"):
                    lines.append(f"失败原因：{item['error']}")
                lines.append(body or "（无输出）")
                lines.append("")
                for finding in branch_findings:
                    if isinstance(finding, dict):
                        child_findings.append({**finding, "task": f"分支「{item.get('title')}」"})
            upstream.insert(0, {
                "title": "分支回传（编排子任务）",
                "capability": "orchestrate",
                "output": "\n".join(lines),
                "data": {"children": child_results},
                "findings": child_findings,
                "deliverable": "",
            })
        # 汇总节点（依赖多个并行节点）额外做一次分路冲突检测：
        # 不同 Agent 的结论打架时，汇总必须把这件事摆出来，而不是把矛盾段落直接拼起来。
        if len(upstream) > 1:
            from .master import conflict as conflict_mod

            try:
                report = conflict_mod.detect(task["project_id"])
                context["conflicts"] = conflict_mod.summary_text(report)
                context["conflict_report"] = report
            except Exception as exc:  # noqa: BLE001 - 冲突检测失败不该拖垮汇总
                bus.publish(
                    "collab.conflict_failed",
                    f"分路冲突检测失败：{type(exc).__name__}",
                    project_id=task.get("project_id"),
                    task_id=task.get("id"),
                    actor="Rabbit Master",
                    level="warn",
                )
                context["conflicts"] = ""
        return context

    def _execute(self, task: dict, agent: dict, execution_id: str, project: dict) -> None:
        started = time.perf_counter()
        # 预置 None：运行时可能直接抛异常（没拿到任何回报），
        # 失败分支要用它判断「有没有用量可记」。
        result: dict | None = None
        try:
            # 只有仍处于 Assigned 的任务才允许进入 Running。
            # 用条件更新而不是无条件 UPDATE：任务在「派发 → 线程真正开跑」这段时间里
            # 可能已经被取消（cancel_project）或人工重排队，无条件写 Running 会把
            # Cancelled 改回 Running，取消动作看起来"没生效"。
            moved = db.x(
                "UPDATE tasks SET status='Running', updated_at=? WHERE id=? AND status='Assigned' "
                "AND (current_execution_id='' OR current_execution_id=?)",
                (db.now(), task["id"], execution_id),
            )
            if moved != 1:
                db.x(
                    "UPDATE executions SET status='Interrupted', finished_at=?, error=? WHERE id=?",
                    (db.now(), "任务已不在 Assigned 状态（被取消或重排队），本次执行丢弃", execution_id),
                )
                return
            bus.publish(
                "task.running",
                f"{agent['name']} 开始执行「{task['title']}」",
                project_id=task["project_id"],
                task_id=task["id"],
                actor=agent["name"],
                payload={"execution_id": execution_id},
            )
            context = self._context(task)
            runtime = runtimes.runtime_for(agent)
            # 流量留痕上下文：
            # 工具层发 HTTP 时把原始请求/响应记进 traffic_log。
            # 用 contextvars 按线程隔离 —— 调度器是多线程的，
            # 共享全局变量会让 A 任务的请求被记到 B 任务名下。
            runtimes.set_trace_context(
                project_id=task.get("project_id") or "",
                task_id=task.get("id") or "",
                execution_id=execution_id,
                tool=task.get("capability") or "",
            )
            try:
                result = runtime.execute(task, agent, context)
            finally:
                runtimes.clear_trace_context()
            latency = int((time.perf_counter() - started) * 1000)
            result.setdefault("latency_ms", latency)

            if not result.get("ok", True):
                raise runtimes.ToolError(str(result.get("output") or "执行器返回失败"))

            self._settle(task, agent, execution_id, result, latency)
        except Exception as exc:  # noqa: BLE001 - 任何异常都必须落到状态机
            latency = int((time.perf_counter() - started) * 1000)
            reason = f"{type(exc).__name__}: {exc}" if not isinstance(exc, (runtimes.ToolError, runtimes.AgentOffline)) else str(exc)
            db.x(
                "UPDATE executions SET status='Failed', finished_at=?, latency_ms=?, error=? WHERE id=?",
                (db.now(), latency, reason[:1000], execution_id),
            )
            # 有回报就记用量：跑到一半失败也是真花了钱。
            if isinstance(result, dict):
                self._record_usage(task, execution_id, result)
            registry.record_result(agent["id"], False, latency)
            self._handle_failure(task, reason, agent_id=agent["id"])
        finally:
            self._inflight.discard(task["id"])

    # -------- 失败处理 --------
    def _discard_execution(self, task: dict, agent: dict, execution_id: str, reason: str, latency: int = 0) -> dict:
        """把一次已经失效的执行结果丢掉（不改任务、不记指标）。"""
        db.x(
            "UPDATE executions SET status='Interrupted', finished_at=?, latency_ms=?, error=? "
            "WHERE id=? AND status='Running'",
            (db.now(), latency, reason, execution_id),
        )
        bus.publish(
            "task.result_discarded",
            f"丢弃「{task['title']}」的迟到结果：{reason}",
            project_id=task["project_id"],
            task_id=task["id"],
            actor=agent["name"],
            level="warn",
            payload={"execution_id": execution_id, "reason": reason},
        )
        return {"ok": False, "error": reason}

    def _settle(self, task: dict, agent: dict, execution_id: str, result: dict, latency: int = 0) -> dict:
        """把一次执行结果落定：审查 → 持久化 → 指标 → 事件 → 记忆。

        本地执行和远端 Worker 回报共用这一段，两条路径的审查强度与状态迁移必须一致，
        否则「拉取模式」就成了绕过审查的后门。

        落定必须绑定「当前这次执行」（tasks.current_execution_id）。否则会出现两类脏结果：
        - 项目已被取消，晚到的执行结果又把任务写成 Completed；
        - 任务已超时/人工重排队，旧执行的迟到回报覆盖了新 attempt。
        这两种情况统一丢弃（执行记 Interrupted），不改任务、不记指标。
        """
        if not result.get("ok", True):
            raise runtimes.ToolError(str(result.get("output") or "执行器返回失败"))
        execution = db.q1("SELECT status FROM executions WHERE id=?", (execution_id,))
        if not execution or execution["status"] != "Running":
            return self._discard_execution(task, agent, execution_id,
                                           f"执行已结束（{(execution or {}).get('status') or '不存在'}）", latency)
        current = db.q1("SELECT status, current_execution_id FROM tasks WHERE id=?", (task["id"],))
        if not current:
            return self._discard_execution(task, agent, execution_id, "任务已删除", latency)
        current_exec = str(current.get("current_execution_id") or "")
        if current_exec and current_exec != execution_id:
            return self._discard_execution(task, agent, execution_id, "不是当前这次执行（旧 attempt 的迟到结果）", latency)
        # ---- 交付物读回（http 型 Agent / 老桥兜底）----
        # CLI 桥在本地已经读过一次；这里兜住「Agent 只回了一句文件路径」的情况：
        # 文件在仓库内就把它读进正文，别把「写了报告」当成「什么都没干」。
        try:
            out_text = str(result.get("output") or "")
            if out_text and artifacts_mod.looks_like_pointer(out_text):
                ws_root = config.DATA_DIR / "workspaces" / str(task.get("project_id") or "")
                ingest_root = ws_root if ws_root.is_dir() else None
                merged, used = artifacts_mod.ingest(out_text, root=ingest_root)
                if used:
                    result["output"] = merged
                    data = result.get("data")
                    if not isinstance(data, dict):
                        data = {}
                    data["artifacts"] = used
                    result["data"] = data
        except Exception:  # noqa: BLE001 - 读文件失败不影响落定
            pass
        verdict = master.review(task, result)
        if not verdict["passed"]:
            raise runtimes.ToolError("审查未通过：" + verdict["verdict"])
        # 编排 lead：它的产出要先等分支回传。子分支还有非终态的，先不落 Completed，
        # 挂回 Blocked（await_children），等 _orchestration_sweep 回传后再做第二次派发。
        # 注意：子任务自己跑完时，它派生的孙分支可能还没完 —— 同样要延迟回传。
        # 只靠 "有没有子任务" 判定会把普通任务也挂起（它们也可能被派过分支），
        # 所以还要认 is_branch / is_lead 两个编排标记。
        #
        # ⚠️ meta 必须从库里重读：lead 是在**执行过程中**调 create_child 派分支的，
        # 派发时传给 _settle 的那份 task 快照里没有 children。用快照判断会得到
        # 「没派过分支」，于是 lead 直接 Completed、分支结果永远回传不回来。
        fresh_meta_raw = (db.q1("SELECT meta FROM tasks WHERE id=?", (task["id"],)) or {}).get("meta")
        meta_now = db.jloads(fresh_meta_raw, {}) or task.get("meta") or {}
        pending_children = self._pending_children({**task, "meta": meta_now})
        is_orchestrator = bool(meta_now.get("is_lead") or meta_now.get("is_branch")
                               or meta_now.get("children") or task.get("parent_task"))
        if pending_children or (is_orchestrator and meta_now.get("children") and not meta_now.get("children_results")):
            # 分支全部已结束但 lead 本身刚返回、还没收到回传 → 同样先挂 Blocked 让 sweep 立刻回传
            return self._defer_for_children(task, agent, execution_id, result, verdict, pending_children)
        cost_ms = int(result.get("latency_ms") or latency or 0)
        # ---- findings 归一化（结构化契约唯一入口）----
        # 外部 Agent 的发现可能出现在三个地方：result.findings（桥已解析）、
        # data.findings、正文里的 ```json 契约块。三条路都收，然后统一归形。
        # 以前只取 result.get("findings")，桥又从不设置 —— 于是任务表里
        # findings 恒为 0，报告/看板/冲突检测全部没有输入。
        found = findings_mod.from_result(result)
        for item in found:
            # 高危/严重但拿不出原始请求响应 → 标「待核实」，不能冒充已验证
            if item["severity"] in ("critical", "high") and not findings_mod.has_evidence(item):
                item["unverified"] = True
        output_data = {**(result.get("data") or {}), "findings": found}
        if found:
            output_data["finding_stats"] = findings_mod.summarize(found)
        settled = db.x(
            "UPDATE tasks SET status='Completed', output=?, output_data=?, error='', updated_at=? "
            "WHERE id=? AND status IN ('Assigned','Running','Reviewing') "
            "AND (current_execution_id='' OR current_execution_id=?)",
            (str(result.get("output") or ""), db.jdumps(output_data),
             db.now(), task["id"], execution_id),
        )
        if settled != 1:
            current_status = (db.q1("SELECT status FROM tasks WHERE id=?", (task["id"],)) or {}).get("status")
            return self._discard_execution(
                task, agent, execution_id,
                f"任务当前状态为 {current_status or '已删除'}，结果已丢弃", cost_ms,
            )
        # ---- 漏洞台账入库 ----
        # 发现以前只活在 output_data 和报告 Markdown 里：没有稳定 ID、没有状态、
        # 也没有可靠的证据聚合口径，攻击图/覆盖账本只能靠临时归并去猜。
        # 落进 findings 表后这些模块都读同一份真值，跨轮次跟踪才有地基。
        # 失败不影响任务完成 —— 台账是附带产物，不能反过来卡住主流程。
        # 先记录原发现者 ID（ledger.record 会更新 agent_id），避免交叉验证失效
        _pre_finders: dict[str, str] = {}
        if found:
            for _f in found[:5]:
                _r0 = db.q1(
                    "SELECT id, agent_id FROM findings WHERE project_id=? AND dedup_key=?",
                    (task["project_id"], ledger.dedup_key(_f.get("title"))),
                )
                if _r0:
                    _pre_finders[_r0["id"]] = str(_r0.get("agent_id") or "")
            try:
                ledger.record(
                    task["project_id"], task["id"], found,
                    execution_id=execution_id,
                    agent_id=str(agent.get("id") or ""),
                )
            except Exception as exc:  # noqa: BLE001
                bus.publish("finding.ledger_error",
                            f"「{task['title']}」的发现写入台账失败：{type(exc).__name__}",
                            project_id=task["project_id"], task_id=task["id"],
                            actor="Ledger", level="warn")

        # ---- 验证闭环 ----
        # 两个方向：
        #   a) 本任务**是**验证任务 → 把它的 verdict 回写到对应发现；
        #   b) 本任务产生了新发现 → 为值得验证的那些派验证任务（交叉验证）。
        # 都不能卡住主流程：验证是质量兜底，不是任务成功的前提。
        # 派发侧不在这里做：`_auto_verify_findings` 早已负责「高危未复现 → 派生
        # vuln_probe 复核任务」，这里只补上**回写**——复核任务跑完后把结论
        # 落到 findings 上，形成 open → verifying → verified/rejected 的闭环。
        _is_verify_task = False
        try:
            _tmeta = db.jloads(task.get("meta"), {}) or {}
            if _tmeta.get("auto_verify") or _tmeta.get("verify_of"):
                _is_verify_task = True
                _verifier_id = str(agent.get("id") or "")
                _by = str(agent.get("name") or _verifier_id or "")
                _verdict = str((output_data or {}).get("verdict") or "").strip()
                _handled_ids: set[str] = set()
                if _verdict in ("verified", "rejected"):
                    # a) 复核任务直接给了裁决：把它挂到本次涉及的每条发现上
                    for _f in (found or [])[:5]:
                        _row = db.q1(
                            "SELECT id, agent_id FROM findings WHERE project_id=? AND dedup_key=?",
                            (task["project_id"], ledger.dedup_key(_f.get("title"))),
                        )
                        if _row:
                            _orig_finder = _pre_finders.get(_row["id"]) or str(_row.get("agent_id") or "")
                            if _verifier_id and _orig_finder == _verifier_id:
                                continue
                            try:
                                verify_mod.mark_verdict(
                                    _row["id"], _verdict, by=_by,
                                    note=str((output_data or {}).get("note") or "")[:800],
                                    verifier_id=_verifier_id,
                                )
                                _handled_ids.add(_row["id"])
                            except ValueError:
                                pass
                else:
                    # b) 没给 verdict：按「复核后是否仍为 confirmed」推断
                    for _f in (found or [])[:5]:
                        _row = db.q1(
                            "SELECT id, status, agent_id FROM findings WHERE project_id=? AND dedup_key=?",
                            (task["project_id"], ledger.dedup_key(_f.get("title"))),
                        )
                        if not _row or _row.get("status") != "verifying":
                            continue
                        _orig_finder = _pre_finders.get(_row["id"]) or str(_row.get("agent_id") or "")
                        if _verifier_id and _orig_finder == _verifier_id:
                            continue
                        _v = "verified" if str(_f.get("confidence")) == "confirmed" else "rejected"
                        try:
                            verify_mod.mark_verdict(_row["id"], _v, by=_by,
                                                    note="复核任务结论推断",
                                                    verifier_id=_verifier_id)
                            _handled_ids.add(_row["id"])
                        except ValueError:
                            pass
                # c) 若复核任务未产出 findings（例如未能复现），按 verify_task_id 兜底收口
                if not _handled_ids:
                    _attached = db.q(
                        "SELECT id, agent_id FROM findings WHERE verify_task_id=? AND status='verifying'",
                        (task["id"],),
                    )
                    _fallback_v = _verdict if _verdict in ("verified", "rejected") else "rejected"
                    for _ar in _attached:
                        _orig_finder = _pre_finders.get(_ar["id"]) or str(_ar.get("agent_id") or "")
                        if _verifier_id and _orig_finder == _verifier_id:
                            continue
                        try:
                            verify_mod.mark_verdict(
                                _ar["id"], _fallback_v, by=_by,
                                note=str((output_data or {}).get("note") or "复核未复现，判定不成立")[:800],
                                verifier_id=_verifier_id,
                            )
                        except ValueError:
                            pass
        except Exception as exc:  # noqa: BLE001 - 验证是兜底，失败不该让任务失败
            bus.publish("finding.verify_error",
                        f"验证闭环处理失败：{type(exc).__name__}: {exc}",
                        project_id=task["project_id"], task_id=task["id"],
                        actor="Verifier", level="warn")

        # ---- 已复现 payload 入库 ----
        # 只有带 request/response 证据的发现才收（payloads.record 内部会再验一次），
        # 疑似的不污染弹药库。失败不影响任务完成。
        if found:
            try:
                payloads_mod.record(task["project_id"], task["id"], found)
            except Exception as exc:  # noqa: BLE001
                bus.publish("payload.record_error",
                            f"「{task['title']}」的 payload 沉淀失败：{type(exc).__name__}",
                            project_id=task["project_id"], task_id=task["id"],
                            actor="Payloads", level="warn")

        # ---- 资产入库----
        # 侦察类工具的产出描述了「目标长什么样」（子域、端口、端点、指纹），
        # 这些是**资产**，不是结论。记进全局资产库后：
        #   · 下个项目规划时知道哪些已经探过，不必从零再来；
        #   · 能回答「这个目标一共测过多少资产」。
        # 失败不影响任务完成 —— 资产入库是附带产物，不能反过来卡住主流程。
        try:
            # 必须传 output_data（含归一化 findings），不是 result.get("data")：
            # 外部 Agent 的发现通常只存在于正文 ```json 块，归一化后才进
            # output_data.findings —— 以前传原始 data，findings 一条都到不了
            # 资产库，资产页签永远是 0（发现 27 条、资产 0 条就是这么来的）。
            _asset_ids = assets.extract_from_result(
                task["project_id"], task.get("capability") or "", output_data
            )
            if _asset_ids:
                _meta_now = db.jloads((db.q1("SELECT meta FROM tasks WHERE id=?", (task["id"],)) or {})
                                     .get("meta"), {}) or {}
                _meta_now["asset_ids"] = _asset_ids[:20]
                db.x("UPDATE tasks SET meta=? WHERE id=?", (db.jdumps(_meta_now), task["id"]))
        except Exception:  # noqa: BLE001 - 资产入库失败不该让任务失败
            pass
        # 过程事件：桥把它压成 steps 放在 data.steps（见 tools/bridge_agent.py:
        # summarize_steps）。落 executions 而不是只塞 tasks.output_data，是因为
        # 一个任务可能被重试多次，每次的过程各不相同 —— 用户要追溯的是「第 N 次
        # 执行时它到底做了什么」，不是「最后一次的最终结论」。
        step_list = (result.get("data") or {}).get("steps") or []
        # meta 合并而不是覆盖：claim 时写进去的 {"mode":"pull"} 与
        # session_id（CLI 会话，任务重试时随 claim 带回给桥做 --resume）都要保住。
        _exec_meta = db.jloads((db.q1("SELECT meta FROM executions WHERE id=?", (execution_id,)) or {})
                               .get("meta"), {}) or {}
        _exec_meta["review"] = verdict
        # 上下文/命令行压缩统计落 executions.meta：桥侧只随回报走，
        # 不落库就没法算「有多少任务被砍过上下文」（metrics.quality 的截断率）。
        _exec_meta.update(metrics.context_meta(result.get("data")))
        _sid = str((result.get("data") or {}).get("session_id") or "")
        if _sid:
            _exec_meta["session_id"] = _sid
        # 二期：桥回报的 meta.prompt_sent（已脱敏）落 executions.prompt。
        # 失败也要写 —— agent 收到 prompt 却跑挂了，会话里同样要显示「收到」。
        _prompt_sent = str((result.get("data") or {}).get("prompt_sent") or "")[:8000]
        db.x(
            "UPDATE executions SET status='Succeeded', finished_at=?, latency_ms=?, output=?, meta=?, steps=?, prompt=? WHERE id=?",
            (db.now(), cost_ms, str(result.get("output") or "")[:4000],
             db.jdumps(_exec_meta),
             db.jdumps(step_list) if step_list else None,
             _prompt_sent or None,
             execution_id),
        )
        # 用量紧跟执行记录落库：再往后有 capture_experience 等可能抛异常的动作，
        # 放到它们后面等于「任务成了但账没记上」。
        self._record_usage(task, execution_id, result)
        registry.record_result(agent["id"], True, cost_ms)
        if agent.get("endpoint"):
            from . import retry_policy as _rp
            _rp.note_success(str(agent["endpoint"]))
        if _is_verify_task:
            try:
                self._refinalize_after_verify(task["project_id"])
            except Exception:  # noqa: BLE001
                pass
        self._tried.pop(task["id"], None)
        self._none_events.pop(task["id"], None)
        bus.publish(
            "task.completed",
            f"完成「{task['title']}」（{cost_ms}ms）",
            project_id=task["project_id"],
            task_id=task["id"],
            actor=agent["name"],
            payload={"execution_id": execution_id, "review": verdict, "latency_ms": cost_ms},
            # 幂等键：一次执行只该产生一条「完成」事件。
            # 有它挡着，即便恢复流程或重复回报再次走到这里，也不会在时间线上多一条。
            idempotency_key=f"task.completed:{task['id']}:{execution_id}",
        )
        # 分支跑完 → 立刻检查它的 lead 能不能回传（等最后一个分支的场景，
        # 否则要等到下一个 tick 才动，界面上会有一段莫名其妙的空窗）。
        self._orchestration_sweep()
        # 上游成功了：被它连累判死的下游要就地复活并重新派发。
        # 早先只有「人工重排 / 自动重发」会管下游，正常完成这条路上没人管 ——
        # 用户看到的就是「上游绿了，下游还是红的」。
        self._revive_downstream(task)
        # 高危/严重但只有「疑似」的结论 → 自动派生最小复现任务。
        # 这是补上「发现之后没人验」的闭环：不自动利用、不扩大范围，
        # 只让另一个执行者用最小请求确认它到底存不存在。
        # 复核任务自己不再派生复核：否则一条 vuln_probe 会产生「复核的复核」，
        # 每轮都消耗一份额度，直到 AUTO_VERIFY_MAX_PER_PROJECT 用完为止。
        if not _is_verify_task:
            self._auto_verify_findings(task, found)
        master.capture_experience(task["project_id"], {**task, "agent_id": agent["id"]}, result)
        master.capture_agent_trait(agent, task, True)
        return {"ok": True, "status": "Completed"}

    def _refinalize_after_verify(self, project_id: str) -> bool:
        """复核完成后重新评估收尾：发现全终态就把项目从降级状态提回 Completed。

        为什么需要：门禁在收尾时把「还有高危未复现」的项目降成 Partially
        Completed，可复核任务是收尾之后才跑的。跑完了没人再评估，
        项目就永久停在 Partially Completed —— 闭环反而断在最后一米。
        """
        if not project_id:
            return False
        project = db.q1("SELECT * FROM projects WHERE id=?", (project_id,))
        if not project or str(project.get("status")) not in ("Partially Completed",):
            return False
        # 还有任务在跑就别急着收尾
        busy = db.q1(
            "SELECT COUNT(*) AS n FROM tasks WHERE project_id=? "
            "AND status IN ('Ready','Assigned','Running','Reviewing','Waiting Approval','Retrying')",
            (project_id,),
        ) or {}
        if int(busy.get("n") or 0) > 0:
            return False
        vs = verify_mod.stats(project_id)
        if int(vs.get("unsettled") or 0) > 0:
            return False
        # 还有失败任务时不能提回 Completed：那会把「有活没干成」洗成成功，
        # 报告看起来完整、实际缺口被永久掩盖。降级状态正是要保留这个事实。
        failed = db.q1(
            "SELECT COUNT(*) AS n FROM tasks WHERE project_id=? AND status='Failed'",
            (project_id,),
        ) or {}
        if int(failed.get("n") or 0) > 0:
            return False
        # 高危全部有结论 → 重新出报告并提回 Completed
        try:
            report = master.report(project_id)
        except Exception:  # noqa: BLE001 - 报告失败不挡状态修正
            report = {}
        db.x("UPDATE projects SET status='Completed', updated_at=? WHERE id=? AND status='Partially Completed'",
             (db.now(), project_id))
        bus.publish(
            "project.refinalized",
            f"验证完成，项目收尾状态更新为 Completed"
            + (f"（报告 v{report.get('version')}）" if report.get("version") else ""),
            project_id=project_id, actor="Verifier", level="info",
            payload={"verify": vs, "report_id": report.get("id")},
        )
        return True

    def _auto_verify_findings(self, task: dict, found: list[dict], force: bool = False) -> int:
        """把「未复现的高危结论」变成一条独立的复核任务（有上限、可关闭）。

        设计约束：
        - 只对**主动验证类**来源生效（agent_task / vuln_probe / exploit / code_review）：
          扫描类工具（path_discover / header_audit）的产出本身就是「观察到的事实 + 状态码」，
          不需要再派一条任务去复现，否则每个项目都会多出一堆低价值节点；
        - 只在 critical/high 且 confidence != confirmed 时触发；
        - 每项目最多 AUTO_VERIFY_MAX_PER_PROJECT 条，且同一来源任务只派生 1 条 —— 防任务爆炸；
        - capability 用 vuln_probe（active，非破坏）：只做最小化确认；
        - 平台不能扩大授权范围，目标沿用来源任务的 payload。
        """
        if not found or not db.setting_bool("security.auto_verify_findings", True):
            return 0
        if str(task.get("capability") or "") not in ("agent_task", "vuln_probe", "exploit",
                                                     "code_review", "generic"):
            return 0
        # 判定口径统一由 verify.needs_verification 决定 —— 这里不再自己写一套。
        # 早先按 confidence!=confirmed 过滤，导致 high+confirmed 这类「自报已复现
        # 但没第二个人验过」的发现永远不进队列（2026-12-02 收敛）。
        risky = [f for f in found if verify_mod.needs_verification(f, dispatch_only=True)]
        if not risky:
            return 0
        project = db.q1("SELECT * FROM projects WHERE id=?", (task["project_id"],))
        if not project:
            return 0
        # 自动派发只在项目**仍处于进行态**时生效：已交付/已取消的项目不该因为
        # 一条旧发现被复活（那样会打乱状态、也让 Worker 领到本该作废的任务）。
        # 但人工补派（backfill）是显式要求重新验证，force=True 绕过这个限制，
        # 并把项目拉回 Running —— 否则新任务在 claim 时会被项目状态挡住。
        status_now = str(project.get("status") or "")
        if status_now not in ("Planning", "Running", "Reviewing", "Paused"):
            if not force:
                return 0
            db.x("UPDATE projects SET status='Running', updated_at=? WHERE id=?",
                 (db.now(), project["id"]))
            bus.publish(
                "project.reopened_for_verify",
                f"项目原状态 {status_now}，因人工补验证重新进入作业状态",
                project_id=project["id"], actor="Verifier", level="warn",
            )
        try:
            made = int((db.q1(
                "SELECT COUNT(*) AS n FROM tasks WHERE project_id=? "
                "AND json_extract(meta,'$.auto_verify')=1", (task["project_id"],)) or {}).get("n") or 0)
            dup = db.q1(
                "SELECT id FROM tasks WHERE project_id=? AND json_extract(meta,'$.verify_of')=? LIMIT 1",
                (task["project_id"], task["id"]),
            )
        except Exception:  # noqa: BLE001 - 老库没有这些 JSON 函数就跳过，不影响完成
            return 0
        if made >= AUTO_VERIFY_MAX_PER_PROJECT or dup:
            return 0
        targets = db.jloads(project.get("targets"), [])
        payload = db.jloads(task.get("payload"), {}) or {}
        target = str(payload.get("target") or (targets[0] if targets else "") or "")
        # 复核任务的目标：来源任务分配的目标优先；多目标项目带上全量，
        # 让安全层能逐条校验（不能只看第一个）。
        if payload.get("targets"):
            verify_targets: dict = {"targets": payload.get("targets")}
        elif len(targets) > 1:
            verify_targets = {"targets": [str(t) for t in targets]}
        else:
            verify_targets = {"target": target}
        lines = [f"- [{f['severity'].upper()}] {f['title']}"
                 + (f"（位置：{f['location']}）" if f.get("location") else "")
                 + (f"\n  {f['detail']}" if f.get("detail") else "")
                 for f in risky[:3]]
        title = f"复核高危发现：{risky[0]['title'][:30]}"
        description = (
            "上游任务给出了下列高危/严重结论，但标记为「待复现」。请做**最小化验证**：\n"
            + "\n".join(lines)
            + "\n\n要求：只用能证明存在性的最小请求，不利用、不写入、不爆破；"
              "确认存在 → confidence=confirmed；证伪 → 在 findings 里写明否定结论与依据。"
        )
        task_id = db.new_id("tk")
        db.insert(
            "INSERT INTO tasks(id, project_id, title, description, objective, capability, status, "
            "priority, risk, payload, meta, deliverable, acceptance, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, project["id"], title[:80], description[:4000],
             f"验证高危结论是否真实存在：{risky[0]['title'][:60]}",
             "vuln_probe", "Ready", 9, "active",
             db.jdumps({**verify_targets, "kind": "exploit", "needs": "exec",
                        "verify_of": task["id"],
                        "assigned_agent": verify_mod.assignable_verifier(risky[0])}),
             db.jdumps({"auto_verify": 1, "verify_of": task["id"]}),
             "逐条说明复现结果（存在/不存在 + 请求与响应证据）",
             "每条结论都要有最小复现请求与响应；否定的也要给出依据", db.now(), db.now()),
        )
        # 把这几条发现推到 verifying，并挂上复核任务 —— 否则台账里它们
        # 永远是 open，报告没法回答「哪些已经有人验过了」（2026-12-02 补）。
        try:
            for _f in risky[:3]:
                _key = ledger.dedup_key(_f.get("title"))
                _row = db.q1(
                    "SELECT id FROM findings WHERE project_id=? AND dedup_key=?",
                    (project["id"], _key),
                )
                if _row:
                    verify_mod.attach_task(_row["id"], task_id)
        except Exception:  # noqa: BLE001 - 状态同步失败不该挡住复核任务
            pass
        # 不再需要「把项目拉回 Running」：上面已限定只在进行态派任务，
        # 终态项目不会被复活。
        bus.publish(
            "finding.needs_verification",
            f"「{task['title']}」有 {len(risky)} 条高危结论待复现，已派生复核任务",
            project_id=project["id"], task_id=task_id, actor="Rabbit Master", level="warn",
            payload={"findings": [f.get("title") for f in risky[:3]], "source_task": task["id"]},
        )
        self._kick()
        return 1

    def _revive_downstream(self, task: dict) -> None:
        """把「等这个任务」的下游拉回可执行，并踢一次调度。

        只救**被级联判死**的（error 是收敛标记），自己失败的不动 ——
        那些归重试策略管，跟着上游一起变绿会把真问题埋掉。

        整段包在 try 里：救下游是加分项，绝不能因为它让「完成」这件事失败。
        """
        try:
            from .master import decomposer as _dec

            result = _dec.revive_after_success(task["project_id"], task["id"])
        except Exception:  # noqa: BLE001 - 复活失败不能拖垮完成流程
            return
        if result.get("revived") or result.get("unlocked"):
            # 立刻踢一次：不然要等下一个 tick（最长几秒）才派发，
            # 用户会觉得「复活了但没人动」。
            self._kick()

    def _record_usage(self, task: dict, execution_id: str, result: dict, purpose: str = "") -> None:
        """把这次执行的 token 用量记到执行记录、任务和用量账上。

        数据从执行器回报里现取（见 backend/usage.py）：claude 的 stream-json 在
        收尾 result 事件里带 usage，桥把它压进 steps 的 done 步骤；别的 CLI 有
        就记、没有就不记。**不估算** —— 拿不到就什么都不写，界面显示「未上报」。

        幂等靠 executions.meta.usage_logged：`_settle` 成功之后还可能抛异常
        （`capture_experience` 之类），`settle_remote` 的兜底会再走一次失败分支。
        没有这个标记，同一份用量会被累加两遍，任务卡上的数字凭空翻倍。

        整段吞异常：用量是附带统计，不能因为它让任务落定失败。
        """
        try:
            got = usage_mod.from_result(result)
            if not got:
                return
            row = db.q1("SELECT meta FROM executions WHERE id=?", (execution_id,))
            if not row:
                return
            meta = db.jloads(row.get("meta"), {}) or {}
            if meta.get("usage_logged"):
                return
            meta["usage_logged"] = True
            meta["usage"] = got
            model = usage_mod.model_of(result)
            if model:
                meta["model"] = model
            db.x(
                "UPDATE executions SET tokens_prompt=?, tokens_completion=?, tokens_cache=?, tokens_total=?, "
                "meta=? WHERE id=?",
                (got["prompt"], got["completion"], got["cache"], got["total"],
                 db.jdumps(meta), execution_id),
            )
            # 任务上累加：一个任务可能被重试多次，每次都是一笔真实开销。
            db.x(
                "UPDATE tasks SET tokens_prompt=tokens_prompt+?, tokens_completion=tokens_completion+?, "
                "tokens_cache=tokens_cache+?, tokens_total=tokens_total+?, "
                "tokens_reported=tokens_reported+1 WHERE id=?",
                (got["prompt"], got["completion"], got["cache"], got["total"], task["id"]),
            )
            quota.record(
                task.get("project_id"), purpose or task.get("capability") or "task", model,
                got["prompt"], got["completion"], total_tokens=got["total"],
                task_id=task["id"], cost_usd=got.get("cost_usd"),
            )
        except Exception:  # noqa: BLE001 - 记账失败不能影响落定
            pass

    def settle_remote(self, task_id: str, execution_id: str, result: dict) -> dict:
        """远端 Worker 上报结果入口。异常不外抛，直接转成失败状态机流转。"""
        task = db.load_task(task_id)
        if not task:
            return {"ok": False, "error": "任务不存在"}
        execution = db.q1("SELECT * FROM executions WHERE id=?", (execution_id,))
        if not execution:
            return {"ok": False, "error": "执行记录不存在"}
        if execution["task_id"] != task_id:
            return {"ok": False, "error": "execution_id 与 task_id 不匹配"}
        if execution["status"] != "Running":
            # 超时后 Supervisor 会把执行标 Timeout；此时 Worker 再回报属于迟到结果，
            # 不能覆盖任务状态，也不能把执行改回 Succeeded（那等于让超时凭空消失）。
            return {"ok": False, "error": f"执行已结束（{execution['status']}），迟到的回报被忽略"}
        if task["status"] == "Completed":
            return {"ok": False, "error": "任务已完成，重复上报被忽略"}
        # 规划任务不走常规审查：它的「产出」是一份 JSON 计划，
        # 处理方式是把计划落库成子任务，而不是给产出打分。
        if (task.get("meta") or {}).get("plan_phase"):
            return self._settle_plan(task, execution, result)
        agent = registry.get_agent(task.get("agent_id") or "") or {"id": "remote", "name": "Remote Worker"}
        started = time.perf_counter()
        try:
            return self._settle(task, agent, execution_id, result)
        except Exception as exc:  # noqa: BLE001
            latency = int((time.perf_counter() - started) * 1000)
            reason = str(exc) if isinstance(exc, runtimes.ToolError) else f"{type(exc).__name__}: {exc}"
            # 失败也把过程留下：诊断"它为什么做错"比看成功轨迹更有用，
            # 而桥已经把 steps 压在 data.steps 里了，不取白不取。
            step_list = (result.get("data") or {}).get("steps") or []
            # session_id（CLI 会话）落进 meta：任务重试时 claim 会把它随 job
            # 带回给桥，桥 --resume 接上原会话 —— 失败后的改派同样受用。
            #
            # ⚠️ 必须**重新读**一次 meta，不能用方法开头那份 execution['meta']：
            # `_settle` 可能已经记过用量（写了 usage_logged 标记）之后才抛异常，
            # 拿旧快照覆盖会把标记抹掉，下一次记账就成了重复累加。
            failed_meta = db.jloads((db.q1("SELECT meta FROM executions WHERE id=?", (execution_id,)) or {})
                                    .get("meta"), {}) or {}
            _sid = str((result.get("data") or {}).get("session_id") or "")
            if _sid:
                failed_meta["session_id"] = _sid
            # 失败也要记：跑到一半才发现上下文被砍，恰恰是最需要诊断的场景。
            failed_meta.update(metrics.context_meta(result.get("data")))
            _prompt_sent = str((result.get("data") or {}).get("prompt_sent") or "")[:8000]
            db.x(
                "UPDATE executions SET status='Failed', finished_at=?, latency_ms=?, error=?, meta=?, steps=?, prompt=? WHERE id=?",
                (db.now(), latency, reason[:1000], db.jdumps(failed_meta),
                 db.jdumps(step_list) if step_list else None,
                 _prompt_sent or None, execution_id),
            )
            # 失败也可能已经烧了 token（跑到一半超时、审查没过），账不能因为失败就不记。
            self._record_usage(task, execution_id, result)
            registry.record_result(agent["id"], False, latency)
            self._handle_failure(task, reason, agent_id=agent["id"])
            return {"ok": False, "error": reason}
        finally:
            self._inflight.discard(task_id)

    # -------- 运行时编排 --------
    def _pending_children(self, task: dict) -> list[str]:
        """lead 任务还没到终态的子任务 id 列表。"""
        meta = task.get("meta") or {}
        if not (meta.get("is_lead") or meta.get("children")):
            return []
        children = meta.get("children") or []
        if not children:
            return []
        marks = ",".join("?" for _ in children)
        states = {
            row["id"]: row["status"]
            for row in db.q(f"SELECT id, status FROM tasks WHERE id IN ({marks})", tuple(children))
        }
        return [cid for cid in children if cid in states and states.get(cid) not in config.TERMINAL_STATES]

    def _defer_for_children(self, task: dict, agent: dict, execution_id: str,
                            result: dict, verdict: dict, pending: list[str]) -> dict:
        """lead 跑完了但分支还没回：记一次成功执行，任务挂回 Blocked 等回传。"""
        cost_ms = int(result.get("latency_ms") or 0)
        # 同样要重读 meta：children 是执行期间写进去的，任务快照里没有。
        fresh = (db.q1("SELECT meta FROM tasks WHERE id=?", (task["id"],)) or {}).get("meta")
        meta = {**(task.get("meta") or {}), **(db.jloads(fresh, {}) or {})}
        meta["await_children"] = True
        meta["is_lead"] = True
        meta["first_run_output"] = str(result.get("output") or "")[:2000]
        with db.tx():
            c_exec = db.x(
                "UPDATE executions SET status='Succeeded', finished_at=?, latency_ms=?, output=?, meta=? "
                "WHERE id=? AND status='Running'",
                (db.now(), cost_ms, str(result.get("output") or "")[:4000],
                 db.jdumps({**(db.jloads((db.q1("SELECT meta FROM executions WHERE id=?", (execution_id,)) or {})
                                        .get("meta"), {}) or {}),
                            "review": verdict,
                            **({"session_id": str((result.get("data") or {}).get("session_id"))}
                               if (result.get("data") or {}).get("session_id") else {})}),
                execution_id),
            )
            if c_exec == 1:
                db.x(
                    "UPDATE tasks SET status='Blocked', error='', meta=?, updated_at=? "
                    "WHERE id=? AND status IN ('Assigned','Running','Reviewing') "
                    "AND (current_execution_id='' OR current_execution_id=?)",
                    (db.jdumps(meta), db.now(), task["id"], execution_id),
                )
        # 这次跑完但还在等分支回传：它已经烧了 token，先记上，
        # 否则同一个任务第二次落定时只记第二笔，第一笔凭空消失。
        self._record_usage(task, execution_id, result)
        registry.record_result(agent["id"], True, cost_ms)
        bus.publish(
            "orch.awaiting_children",
            f"「{task['title']}」进入等待：{len(pending)} 个分支尚未回传",
            project_id=task["project_id"],
            task_id=task["id"],
            actor="Orchestrator",
            payload={"pending": pending},
        )
        return {"ok": True, "status": "Blocked"}

    def _orchestration_sweep(self) -> None:
        """分支回传扫描：子任务全部到终态的 lead，从 Blocked 放回 Ready。"""
        for row in db.q("SELECT * FROM tasks WHERE status='Blocked'"):
            task = db.parse_task(row)
            meta = task.get("meta") or {}
            children = meta.get("children") or []
            if not children or not meta.get("await_children"):
                continue
            if self._pending_children(task):
                continue
            results: list[dict] = []
            for cid in children:
                child = db.q1("SELECT * FROM tasks WHERE id=?", (cid,))
                if not child:
                    continue
                data = db.jloads(child.get("output_data"), {})
                results.append({
                    "task_id": cid,
                    "title": child["title"],
                    "capability": child.get("capability"),
                    "status": child["status"],
                    "error": child.get("error") or "",
                    "output": (child.get("output") or "")[:1500],
                    "findings": (data or {}).get("findings") or [],
                })
            meta["children_results"] = results
            meta["await_children"] = False
            moved = db.x(
                "UPDATE tasks SET status='Ready', agent_id=NULL, meta=?, error='', updated_at=? "
                "WHERE id=? AND status='Blocked'",
                (db.jdumps(meta), db.now(), task["id"]),
            )
            if moved == 1:
                # 项目可能已经收尾（lead 先完成、分支后派生的情况）：
                # 不把项目拉回调度，lead 回到 Ready 也没人来派它。
                project = db.q1("SELECT status FROM projects WHERE id=?", (task["project_id"],))
                if project and project["status"] in ("Completed", "Partially Completed", "Failed"):
                    db.x("UPDATE projects SET status='Running', updated_at=? WHERE id=?",
                         (db.now(), task["project_id"]))
                    bus.publish("project.resumed",
                                f"项目因分支回传重新进入调度：{task['project_id']}",
                                project_id=task["project_id"], task_id=task["id"],
                                actor="Orchestrator")
                bus.publish(
                    "orch.children_returned",
                    f"「{task['title']}」的 {len(results)} 个分支已回传，lead 重新进入调度",
                    project_id=task["project_id"],
                    task_id=task["id"],
                    actor="Orchestrator",
                    payload={"children": [r["task_id"] for r in results]},
                )

    def create_child_task(self, parent_task_id: str, goal: str, capability: str = "",
                          title: str = "", actor: str = "lead", executor: str = "") -> dict:
        """lead 任务在运行中动态派生一个子任务（Lancer create_child_thread 的对应物）。

        上限硬约束：深度（RABBIT_MAX_ORCH_DEPTH，默认 4）、单项目树规模
        （RABBIT_MAX_ORCH_TREE，默认 32）、单个 lead 的子任务数
        （RABBIT_MAX_ORCH_CHILDREN，默认 8）。超限抛 RuntimeError —— 对 lead
        返回错误文本比抛 500 更利于模型自己收敛。

        executor（可选）：lead 按「终端能力档案」指名的偏好执行者（名字或 id）。
        这是**软偏好**不是硬指派：偏好的终端领活时有优先窗口，离线/满载时
        其它 Worker 自动兜底 —— 分工权在 lead，可靠性由平台保。
        指名的终端不存在或离线会抛 ValueError，让 lead 换一个名字重试，
        而不是静默丢掉它的分工决策。
        """
        goal = str(goal or "").strip()
        if not goal:
            raise ValueError("goal 不能为空")
        if len(goal) > 16000:
            raise ValueError("goal 过长（>16000 字符），请拆分描述")
        parent = db.load_task(parent_task_id)
        if not parent:
            raise ValueError("父任务不存在")
        project = db.q1("SELECT * FROM projects WHERE id=?", (parent["project_id"],))
        if not project:
            raise ValueError("父任务所属项目不存在")
        if project["status"] not in ("Planning", "Running"):
            raise RuntimeError("项目不在运行中，不能派生子任务")
        parent_meta = parent.get("meta") or {}
        # 深度：沿 parent_task 链向上走
        depth = 1
        cursor = str(parent.get("parent_task") or "")
        while cursor and depth <= ORCH_MAX_DEPTH + 1:
            depth += 1
            cursor = str((db.q1("SELECT parent_task FROM tasks WHERE id=?", (cursor,)) or {}).get("parent_task") or "")
        if depth + 1 > ORCH_MAX_DEPTH:
            raise RuntimeError(f"编排深度超限（当前 {depth} 层，上限 {ORCH_MAX_DEPTH}）")
        # 树规模：本项目已派生的子任务总数
        tree = int((db.q1(
            "SELECT COUNT(*) AS n FROM tasks WHERE project_id=? AND parent_task<>''",
            (parent["project_id"],),
        ) or {}).get("n") or 0)
        if tree + 1 > ORCH_MAX_TREE:
            raise RuntimeError(f"项目编排树规模超限（{tree}/{ORCH_MAX_TREE}）")
        siblings = [c for c in (parent_meta.get("children") or []) if isinstance(c, str)]
        if len(siblings) + 1 > ORCH_MAX_CHILDREN:
            raise RuntimeError(f"该 lead 的子任务数超限（{len(siblings)}/{ORCH_MAX_CHILDREN}）")
        # 2026-11-12 起不再按能力分类白名单改写：capability 只是语义描述。
        # 安全层对未知值取默认风险下限，与原 agent_task 一致。
        capability = str(capability or "").strip() or "agent_task"
        # 偏好执行者解析：名字或 id 都收（主 Agent 的 assign_to 同款宽容匹配）。
        # 必须在线；边界不够的当场拒绝 —— 只读终端接不了 exec 分支，
        # 与其让任务派下去再被安全层拦，不如让 lead 立刻换个指名。
        prefer_id, prefer_name = "", ""
        executor = str(executor or "").strip()
        if executor:
            norm = re.sub(r"[\s_\-]+", "", executor).lower()
            target = None
            for a in registry.list_agents():
                if a["id"] == executor or re.sub(r"[\s_\-]+", "", a["name"]).lower() == norm:
                    target = a
                    break
            if not target:
                raise ValueError(f"找不到执行终端「{executor}」，请从花名册里选")
            if target.get("status") not in registry.ONLINE_STATES:
                raise ValueError(f"执行终端「{target['name']}」当前离线，请换一个或留空")
            # 权限边界在 claim 时按 payload.needs 硬过滤；这里不再从
            # capability 反推动作类（分类映射已移除）。
            prefer_id, prefer_name = target["id"], target["name"]
        task_id = db.new_id("tk")
        targets = db.jloads(project.get("targets"), [])
        payload: dict = {}
        if targets and capability not in ("orchestrate",):
            # 单目标写 target；多目标写全量 targets（供安全层逐条校验）。
            if len(targets) == 1:
                payload["target"] = str(targets[0])
            else:
                payload["targets"] = [str(t) for t in targets]
        meta: dict = {"parent_task": parent_task_id, "children": [], "created_by": actor}
        if prefer_id:
            meta["prefer_executor"] = prefer_id
            meta["prefer_executor_name"] = prefer_name
            # 偏好保护期：在这之前，非指名的 Worker 连"放宽轮"也不许抢。
            # 没有它，prefer 等于没有 —— claim 里 `for strict in (True, False)` 是
            # 同一次请求里背靠背跑两轮，指名者只要比别的 Worker 晚到一次轮询，
            # 放宽轮就把活截走了（实测：指名 Codex，实际被 Claude Code 领走）。
            meta["prefer_until"] = _prefer_deadline()
        deferred = False
        # 子任务落库与父任务 meta 的 children 列表必须在同一个事务里做「读-改-写」：
        # lead 并发派生两个分支时，两边各自读到同一份旧列表再覆盖写回，
        # 后写的那个会把另一个子任务从 children 里抹掉 —— 父任务永远等不到
        # 那个分支的回传，编排就此断一条腿。
        with db.tx() as _c:
            fresh_parent = _c.execute("SELECT status, meta FROM tasks WHERE id=?",
                                      (parent_task_id,)).fetchone()
            if not fresh_parent:
                raise ValueError("父任务不存在")
            live_meta = db.jloads(fresh_parent["meta"], {}) or {}
            live_children = [c for c in (live_meta.get("children") or []) if isinstance(c, str)]
            if task_id not in live_children:
                live_children.append(task_id)
            parent_meta.update(live_meta)
            parent_meta["children"] = live_children
            parent_meta["is_lead"] = True
            _c.execute(
                "INSERT INTO tasks(id, project_id, title, description, capability, status, priority, "
                "risk, payload, meta, created_at, updated_at, parent_task) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    task_id, parent["project_id"], (title or goal)[:60], goal, capability, "Ready", 5,
                    "", db.jdumps(payload), db.jdumps(meta), db.now(), db.now(), parent_task_id,
                ),
            )
            # 父任务已经收尾（不落 Completed 而是挂回 Blocked）：分支一到终态，
            # 平台就会把结果回传给 lead、重新派发一次做汇总。
            # 没有这一步，"lead 先跑完、分支后派生"就永远等不到回传 —— 正是
            # native lead 秒回、LLM lead 慢跑这两种节奏都必须成立的原因。
            if str(fresh_parent["status"]) in ("Completed", "Failed"):
                parent_meta["await_children"] = True
                parent_meta.pop("children_results", None)
                moved = _c.execute(
                    "UPDATE tasks SET status='Blocked', meta=?, updated_at=? "
                    "WHERE id=? AND status IN ('Completed','Failed')",
                    (db.jdumps(parent_meta), db.now(), parent_task_id),
                ).rowcount
                deferred = moved == 1
            else:
                _c.execute("UPDATE tasks SET meta=?, updated_at=? WHERE id=?",
                           (db.jdumps(parent_meta), db.now(), parent_task_id))
        if deferred:
            bus.publish(
                "orch.lead_reopened",
                f"「{parent['title']}」已收尾，因新分支派生重新挂起等待回传",
                project_id=parent["project_id"],
                task_id=parent_task_id,
                actor="Orchestrator",
            )
        bus.publish(
            "orch.child_created",
            f"「{parent['title']}」派生分支「{(title or goal)[:40]}」（{capability}）",
            project_id=parent["project_id"],
            task_id=task_id,
            actor=actor,
            payload={"parent_task": parent_task_id, "capability": capability},
        )
        db.audit(actor, "orchestration.child_created", task_id,
                 {"parent_task": parent_task_id, "capability": capability,
                  "prefer_executor": prefer_name or ""})
        self._kick()
        return db.load_task(task_id) or {}

    def create_manual_task(self, project_id: str, title: str, capability: str,
                           description: str = "", payload: dict | None = None) -> dict:
        """手工加任务（容器驱动 / 编排补位 / 人工补测），不经过规划器。"""
        title = str(title or "").strip()
        if not title:
            raise ValueError("title 不能为空")
        project = db.q1("SELECT * FROM projects WHERE id=?", (project_id,))
        if not project:
            raise ValueError("项目不存在")
        if project["status"] not in ("Draft", "Planning", "Running"):
            raise RuntimeError("项目不在可编辑状态（Draft/Planning/Running）")
        capability = str(capability or "").strip().lower()
        if not capability:
            raise ValueError("capability 必填")
        risk = ""
        if capability.startswith("mcp:"):
            # MCP 能力不在内置能力表里（它们来自远端 Server 的工具列表），
            # 但白名单说明里明确写了「手动建任务写 mcp:server:工具 照样能执行」——
            # 校验口径必须跟着走，否则那句话是空头承诺。
            # 只校验「Server 已登记 + 工具确实存在」，风险分级交给 policy 层
            # （它会按 mcp: 前缀判成 active）。
            from . import mcp as mcp_mod

            parsed = mcp_mod.parse_capability(capability)
            if not parsed:
                raise ValueError("能力名格式应为 mcp:<server>:<tool>")
            server_name, tool_name = parsed
            server = mcp_mod.find_by_name(server_name)
            if not server:
                raise ValueError(f"MCP 服务器 {server_name} 未登记或已停用")
            if tool_name not in {t["name"] for t in server.get("tools") or []}:
                raise ValueError(f"MCP 服务器 {server_name} 上没有工具 {tool_name}（先刷新工具列表）")
            risk = "active"
        elif capability != "generic" and capability not in security.RISK_BY_CAPABILITY:
            raise ValueError(f"未知能力：{capability}")
        task_id = db.new_id("tk")
        targets = db.jloads(project.get("targets"), [])
        clean_payload = payload if isinstance(payload, dict) else {}
        if targets and "target" not in clean_payload and "targets" not in clean_payload \
                and capability not in ("orchestrate", "container_exec"):
            if len(targets) == 1:
                clean_payload["target"] = str(targets[0])
            else:
                clean_payload["targets"] = [str(t) for t in targets]
        db.insert(
            "INSERT INTO tasks(id, project_id, title, description, capability, status, priority, "
            "risk, payload, meta, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, project_id, title[:80], str(description or "")[:4000], capability, "Ready", 5,
             risk, db.jdumps(clean_payload), db.jdumps({"manual": True}), db.now(), db.now()),
        )
        bus.publish("task.created_manual", f"手工添加任务「{title}」（{capability}）",
                    project_id=project_id, task_id=task_id, actor="operator")
        db.audit("operator", "task.manual_create", task_id, {"capability": capability})
        if project["status"] in ("Planning", "Running"):
            self._kick()
        return db.load_task(task_id) or {}

    def set_child_gate(self, task_id: str, gate: str, actor: str = "operator") -> dict:
        """编排门控：continue 继续 / stop 急停。

        stop 时递归取消整棵子树（并作废在跑执行），再把 lead 放回 Ready
        —— 让它拿着"部分回传"去汇总，而不是永远挂着。
        """
        gate = str(gate or "").strip().lower()
        if gate not in ("continue", "stop"):
            raise ValueError("gate 必须是 continue / stop")
        task = db.load_task(task_id)
        if not task:
            raise ValueError("任务不存在")
        meta = task.get("meta") or {}
        children = [c for c in (meta.get("children") or []) if isinstance(c, str)]
        if not children:
            raise ValueError("该任务没有编排子分支")
        meta["child_gate"] = gate
        cancelled: list[str] = []
        if gate == "stop":
            # BFS 收集整棵子树
            stack = list(children)
            descendants: list[str] = []
            while stack:
                current = stack.pop()
                if current in descendants:
                    continue
                descendants.append(current)
                row = db.q1("SELECT meta FROM tasks WHERE id=?", (current,))
                for grandchild in (db.jloads((row or {}).get("meta"), {}).get("children") or []):
                    if isinstance(grandchild, str):
                        stack.append(grandchild)
            for cid in descendants:
                row = db.q1("SELECT status FROM tasks WHERE id=?", (cid,))
                if not row or row["status"] in config.TERMINAL_STATES:
                    continue
                db.x(
                    "UPDATE tasks SET status='Cancelled', updated_at=? WHERE id=? AND status NOT IN ('Completed','Failed','Cancelled')",
                    (db.now(), cid),
                )
                db.x(
                    "UPDATE executions SET status='Interrupted', finished_at=?, error=? "
                    "WHERE task_id=? AND status='Running'",
                    (db.now(), "lead 触发急停（gate=stop），子任务取消", cid),
                )
                self._inflight.discard(cid)
                cancelled.append(cid)
        # 等待回传的 lead 仅在急停（gate=stop）时强制放行（带部分结果）
        if gate == "stop" and meta.get("await_children"):
            pending = self._pending_children(task)
            results = []
            for cid in children:
                child = db.q1("SELECT id, title, status, output, error FROM tasks WHERE id=?", (cid,))
                if not child:
                    continue
                results.append({
                    "task_id": cid, "title": child["title"], "status": child["status"],
                    "error": child.get("error") or "（急停）",
                    "output": (child.get("output") or "")[:1500], "findings": [],
                })
            meta["children_results"] = results
            meta["await_children"] = False
            db.x(
                "UPDATE tasks SET status='Ready', agent_id=NULL, meta=?, updated_at=? "
                "WHERE id=? AND status='Blocked'",
                (db.jdumps(meta), db.now(), task_id),
            )
            if pending:
                self._inflight.discard(task_id)
        db.x("UPDATE tasks SET meta=?, updated_at=? WHERE id=?", (db.jdumps(meta), db.now(), task_id))
        bus.publish(
            "orch.gate_changed",
            f"「{task['title']}」编排门控切换为 {gate}" + (f"，急停 {len(cancelled)} 个子任务" if cancelled else ""),
            project_id=task["project_id"], task_id=task_id, actor=actor,
            level="warn" if gate == "stop" else "info",
            payload={"gate": gate, "cancelled": cancelled},
        )
        db.audit(actor, "orchestration.gate", task_id, {"gate": gate, "cancelled": cancelled})
        self._kick()
        return {"task_id": task_id, "gate": gate, "cancelled": cancelled}

    def _plan_wait_expired(self, task: dict) -> bool:
        """规划任务等主 Agent 领取是否已超时。

        单独算而不是复用任务的 task_timeout：规划任务从没被领取过，
        没有 execution 可查，而 task_timeout 是给「已经在跑」的执行用的。
        这里给它一个独立上限（默认 1800 秒），够桥启动，也不会让人干等。
        """
        meta = task.get("meta") or {}
        anchor = str(meta.get("wait_started_at") or task.get("created_at") or "")
        try:
            created = datetime.fromisoformat(anchor)
        except (TypeError, ValueError):
            return False
        waited = (datetime.now(created.tzinfo) - created).total_seconds()
        limit = db.setting_int("orchestrator.plan_wait_timeout", 1800)
        return waited > max(30, limit)

    def _handle_plan_failure(self, task: dict, reason: str) -> None:
        """规划任务失败：先请主 Agent 重试，重试用尽 → 项目 Failed。"""
        attempt = int(task.get("attempts") or 0)
        max_attempts = int(db.get_setting("orchestrator.max_attempts", "2") or 2)
        project = db.q1("SELECT * FROM projects WHERE id=?", (task["project_id"],))
        if not project:
            return

        if attempt < max_attempts:
            meta = dict(task.get("meta") or {})
            meta["wait_started_at"] = db.now()
            next_attempt = attempt + 1
            db.x(
                "UPDATE tasks SET status='Ready', attempts=?, error=?, meta=?, updated_at=? WHERE id=?",
                (next_attempt, reason[:900], db.jdumps(meta), db.now(), task["id"]),
            )
            bus.publish(
                "plan.retrying",
                f"主 Agent 给的计划无法使用，已请它重试（第 {next_attempt}/{max_attempts} 次）：{reason[:160]}",
                project_id=project["id"],
                task_id=task["id"],
                actor="Orchestrator",
                level="warn",
                payload={"attempt": next_attempt, "reason": reason[:400]},
            )
            return

        # 重试用尽：项目失败。附上主 Agent 最后一次输出的尾部，
        # 「它到底交了什么回来」是诊断的第一现场。
        output_tail = str(task.get("output") or "")[-500:]
        detail = f"{reason}" + (f"｜主 Agent 最后输出尾部：{output_tail}" if output_tail.strip() else "")
        db.x("UPDATE tasks SET status='Failed', error=?, updated_at=? WHERE id=?",
             (detail[:1200], db.now(), task["id"]))
        db.x("UPDATE projects SET status='Failed', paused_reason=?, updated_at=? WHERE id=?",
             (f"规划失败：{reason[:300]}", db.now(), project["id"]))
        bus.publish(
            "project.failed",
            f"项目规划失败：主 Agent 连续 {max_attempts} 次未能给出可用计划。{reason[:200]}",
            project_id=project["id"],
            task_id=task["id"],
            actor="Orchestrator",
            level="error",
            payload={"reason": reason[:400], "attempts": max_attempts},
        )

    # 可恢复类失败：重发有意义。意图类（计划本身不对）与不可恢复错误不在其中 ——
    # 重发多少次结果都一样，只会把「真问题」埋在无穷重试里。
    REQUEUEABLE_LAYERS = ("connect", "empty", "provider", "circuit")

    def _auto_requeue(self, task: dict, decision: dict, reason: str) -> bool:
        """自动重发一次。返回 True = 已重排，False = 这次真的该判死。

        为什么要它
        ------
        五层重试管的是「这一次怎么再试一遍」，它有自己的次数上限（默认 2）。
        上限一到 status 就被写成 Failed，**再没有任何代码会碰它**；
        下游跟着「上游任务失败，依赖无法满足」级联判死，整条链断在这里。
        「失败了为什么不能自动重新发」问的就是这一步。

        所以这里加的是一个**独立预算**（meta.auto_requeues，默认 3 次），
        和 attempts 分开记 —— 复用 attempts 的话，一重排就把重试次数记满，
        下一次失败立刻又是「已达上限」，等于没重排。
        """
        if not db.setting_bool("orchestrator.auto_requeue", True):
            return False
        # 不可恢复错误（余额不足 / 未登录 / 越权 / 模型不存在）：重发多少次都是
        # 同一个结果，只会白占槽位。优先认 decision 里的显式标志 ——
        # 早先只靠 reason 里有没有「不可恢复」四个字来判断，改一次文案就会失效
        # （2026-11-17 实测：余额不足重试 5 次 + 自动重发 3 次，8 次全是 0 秒失败）。
        if decision.get("permanent"):
            return False
        layer = str(decision.get("layer") or "")
        if layer not in self.REQUEUEABLE_LAYERS:
            return False
        if "不可恢复" in str(decision.get("reason") or ""):
            return False
        limit = db.setting_int("orchestrator.max_requeues", 3)
        if limit <= 0:
            return False
        meta = db.jloads(task.get("meta"), {}) or {}
        used = int(meta.get("auto_requeues") or 0)
        if used >= limit:
            # 预算用完：把「重试过」这件事写进失败原因。
            # 不写的话用户看到的就是「为什么不能自动重发」——其实重发过了。
            decision["reason"] = f"{decision['reason']}（已自动重发 {used} 次仍未成功）"
            return False
        used += 1
        # 退避 30s / 60s / 120s / 240s（封顶 300s）。别对着一个坏端点狂打。
        delay = min(300, 30 * (2 ** (used - 1)))
        meta["auto_requeues"] = used
        meta["retry_after"] = (
            datetime.now().astimezone() + timedelta(seconds=delay)
        ).isoformat(timespec="seconds")
        for flag in ("no_agent", "no_agent_since", "waiting_claim"):
            meta.pop(flag, None)
        db.x(
            "UPDATE tasks SET status='Ready', error=?, meta=?, updated_at=? WHERE id=?",
            (f"自动重发第 {used}/{limit} 次（{delay}s 后重试）：{reason[:280]}",
             db.jdumps(meta), db.now(), task["id"]),
        )
        bus.publish(
            "task.requeued",
            f"自动重发「{task['title']}」第 {used}/{limit} 次"
            f"（{delay}s 后重试）：{str(decision.get('reason') or '')[:100]}",
            project_id=task["project_id"],
            task_id=task["id"],
            actor="Rabbit Master",
            level="warn",
            payload={"requeue": used, "limit": limit, "delay": delay,
                     "layer": layer, "reason": reason[:400]},
        )
        # 下游与项目一起拉回可调度状态：只救上游不救下游，
        # 看板上会表现为「上游又跑起来了，下游却仍是失败」。
        try:
            from .master import decomposer as _dec

            _dec.revive_dependents(task["project_id"], task["id"])
            proj = db.q1("SELECT status FROM projects WHERE id=?", (task["project_id"],))
            if proj and proj["status"] in ("Reviewing", "Completed", "Failed",
                                           "Partially Completed", "Cancelled"):
                db.x("UPDATE projects SET status='Running', paused_reason='', updated_at=? WHERE id=?",
                     (db.now(), task["project_id"]))
        except Exception:  # noqa: BLE001 - 复活下游是加分项，不能拖垮重发流程
            pass
        # 清掉排除名单：换人重试是重发的意义之一，不清就永远只有原 Agent 可选。
        self._tried.pop(task["id"], None)
        self._none_events.pop(task["id"], None)
        self._claim_events.pop(task["id"], None)
        return True

    def _handle_failure(self, task: dict, reason: str, agent_id: str = "") -> None:
        with _LOCK:
            task = db.load_task(task["id"]) or task
            if task["status"] in ("Completed", "Cancelled", "Failed"):
                return
            # 规划任务失败不走「重规划」：replanner 会去生成替代任务，
            # 但规划任务本身没有可替代性 —— 要么主 Agent 重给一份，要么项目直接失败
            # （平台模板已随「规划归主 Agent」移除，不再有代拆这条路）。
            # 硬塞给 replanner 只会造出一堆莫名节点。
            if (task.get("meta") or {}).get("plan_phase"):
                self._handle_plan_failure(task, reason)
                return
            tried = self._tried.setdefault(task["id"], [])
            if agent_id and agent_id not in tried:
                tried.append(agent_id)
            attempt = int(task.get("attempts") or 0)
            decision = master.replan(task, reason, attempt, tried)

            if decision["action"] == "fail":
                requeued = self._auto_requeue(task, decision, reason)
                if requeued:
                    return
                db.x(
                    "UPDATE tasks SET status='Failed', error=?, updated_at=? WHERE id=? AND status NOT IN ('Completed','Cancelled')",
                    (decision["reason"][:900], db.now(), task["id"]),
                )
                bus.publish(
                    "task.failed",
                    f"失败「{task['title']}」：{decision['reason']}",
                    project_id=task["project_id"],
                    task_id=task["id"],
                    actor="Rabbit Master",
                    level="error",
                    payload={"attempts": attempt, "reason": decision["reason"],
                             "layer": decision.get("layer")},
                )
                from .master import replanner

                replanner.record_experience(task["project_id"], task, reason)
                self._tried.pop(task["id"], None)
                self._none_events.pop(task["id"], None)
                return

            # ---- 意图类失败：计划本身不可用 → 重规划（换人没用）----
            if decision["action"] == "replan":
                meta = db.jloads(task.get("meta"), {}) or {}
                meta["replan_requested"] = True
                db.x(
                    "UPDATE tasks SET status='Retrying', error=?, meta=?, updated_at=? "
                    "WHERE id=? AND status NOT IN ('Completed','Cancelled')",
                    (decision["reason"][:900], db.jdumps(meta), db.now(), task["id"]),
                )
                bus.publish(
                    "task.replanning",
                    f"重规划「{task['title']}」：{decision['reason']}",
                    project_id=task["project_id"],
                    task_id=task["id"],
                    actor="Rabbit Master",
                    level="warn",
                    payload=decision,
                )
                return

            db.x(
                "UPDATE tasks SET status='Retrying', error=?, updated_at=? "
                "WHERE id=? AND status NOT IN ('Completed','Cancelled')",
                (reason[:900], db.now(), task["id"]),
            )
            bus.publish(
                "task.retrying",
                f"重规划「{task['title']}」：{decision['reason']}",
                project_id=task["project_id"],
                task_id=task["id"],
                actor="Rabbit Master",
                level="warn",
                payload=decision,
            )
            target_agent = decision.get("agent_id")
            if decision["action"] == "retry":
                if tried:
                    tried.pop()
            elif target_agent:
                db.x("UPDATE tasks SET agent_id=?, updated_at=? WHERE id=?", (target_agent, db.now(), task["id"]))
            meta = db.jloads(task.get("meta"), {}) or {}
            meta.pop("no_agent", None)
            # 拉取型 Worker 失败后必须真的能换人：payload.assigned_agent 若还
            # 钉着故障 Worker，它会一直在 claim 里抢回同一个任务，健康同伴
            # 永远接不到。这里把失败者记进黑名单，并在有其它在线 Worker 时
            # 解除指名，让任务重新变成「谁都能领」。
            # 只有存在**替代** Worker 时才拉黑：单 Worker 部署把唯一执行者
            # 拉黑，任务就永远没人接（宁可再试它一次）。
            if agent_id:
                alt_ready = any(
                    a.get("id") != agent_id
                    and str(a.get("kind") or "").lower() == "remote"
                    and str(a.get("status") or "") in registry.ONLINE_STATES
                    for a in registry.list_agents()
                )
                if alt_ready:
                    excluded = [str(x) for x in (meta.get("excluded_agents") or [])]
                    if agent_id not in excluded:
                        excluded.append(agent_id)
                    meta["excluded_agents"] = excluded[:12]
                    payload = db.jloads(task.get("payload"), {}) or {}
                    if str(payload.get("assigned_agent") or "") == agent_id:
                        payload.pop("assigned_agent", None)
                        db.x("UPDATE tasks SET payload=?, updated_at=? WHERE id=?",
                             (db.jdumps(payload), db.now(), task["id"]))
                else:
                    # 没有替代者：至少别把它永久钉死在 payload 上，下一轮
                    # 让它自己重试；但不写 excluded_agents。
                    meta.pop("excluded_agents", None)
            retry_after = int(decision.get("retry_after") or 0)
            if retry_after > 0:
                meta["retry_after"] = (datetime.now().astimezone()
                                       + timedelta(seconds=retry_after)).isoformat(timespec="seconds")
            else:
                meta.pop("retry_after", None)
            db.x("UPDATE tasks SET status='Ready', meta=?, updated_at=? "
                 "WHERE id=? AND status NOT IN ('Completed','Cancelled')",
                 (db.jdumps(meta), db.now(), task["id"]))

    # -------- 收尾 --------
    def _finish_project(self, project: dict, tasks: list[dict]) -> None:
        project_id = project["id"]
        # 原子抢占收尾权：两个 tick 可能拿着同一份 Running 快照同时走到这里，
        # 用内存里的 project["status"] 判幂等会生成两份报告（v1/v2）和两条完成事件。
        claimed = db.x(
            "UPDATE projects SET status='Reviewing', updated_at=? WHERE id=? AND status IN ('Planning','Running')",
            (db.now(), project_id),
        )
        if claimed != 1:
            return
        ok = sum(1 for t in tasks if t["status"] == "Completed")
        failed = sum(1 for t in tasks if t["status"] == "Failed")
        # 三态收敛：全成 Completed、全败 Failed、混合 Partially Completed。
        # 以前混合也报 Completed，等于用汇总状态掩盖失败任务，报告和看板都会失真。
        if failed == 0:
            status = "Completed"
        elif ok == 0:
            status = "Failed"
        else:
            status = "Partially Completed"
        # ---- 目标驱动循环（必须先于报告）----
        # 还有没测透的资产、轮次没到上限，就把覆盖账本交给主 Agent，由它决定
        # 续拆还是宣布收尾。以前这段在 master.report() 之后跑：每次续轮都会先
        # 落一份「阶段报告」，项目状态也在 Completed / Planning 之间来回抖。
        if ok > 0:
            try:
                from . import exploration

                decision = exploration.next_round_decision(project_id, ok, failed)
            except Exception as exc:  # noqa: BLE001 - 账本故障不能挡住收尾
                decision = None
                bus.publish("loop.skipped", f"覆盖账本计算失败，跳过续轮判断：{exc}",
                            project_id=project_id, actor="Rabbit Master", level="warn")
            if decision:
                try:
                    queued = bool(master.plan_next_round(project, decision).get("queued"))
                except Exception as exc:  # noqa: BLE001
                    queued = False
                    bus.publish("loop.skipped", f"下一轮发起失败：{exc}",
                                project_id=project_id, actor="Rabbit Master", level="warn")
                if queued:
                    # 项目已回 Planning 等主 Agent 回报，本轮不发 project.finished，
                    # 也不生成报告；主 Agent 续拆 → _settle_plan 推回 Running，
                    # 宣布收尾 → 再次走到这里，那时才真正收尾。
                    return
        # ---- 交付门禁：还有高危没复现的，不许算「完成」 ----
        # 以前只要任务全 Succeeded 就写 Completed，哪怕 92 条发现一条都没验证过。
        # 这里如实降级并说明原因，而不是把「跑完了」冒充「做完了」。
        try:
            _vs = verify_mod.stats(project_id)
            _unsettled_high = db.q1(
                "SELECT COUNT(*) AS n FROM findings WHERE project_id=? AND status IN ('open','verifying') "
                "AND severity IN ('high','critical')", (project_id,),
            ) or {}
            _n_high = int(_unsettled_high.get("n") or 0)
            if status == "Completed" and _n_high > 0:
                status = "Partially Completed"
                bus.publish(
                    "project.verify_gate",
                    f"仍有 {_n_high} 条高危发现未复现，项目不标记为完成",
                    project_id=project_id, actor="Verifier", level="warn",
                    payload={"unsettled_high": _n_high, "unsettled": _vs.get("unsettled", 0),
                             "coverage": _vs.get("coverage", 0)},
                )
        except Exception:  # noqa: BLE001 - 门禁故障不该挡住收尾
            pass
        try:
            report = master.report(project_id)
            report_id = report.get("id")
        except Exception as exc:  # noqa: BLE001
            report_id = None
            bus.publish("report.failed", f"报告生成失败：{exc}", project_id=project_id, actor="Rabbit Master", level="error")
            # 报告渲染失败也要留一份可读产出，不能"项目结束但报告中心是空的"
            try:
                from .master import reporter as reporter_mod

                report_id = (reporter_mod.fallback(project_id, f"{type(exc).__name__}: {exc}") or {}).get("id")
            except Exception:  # noqa: BLE001 - 兜底再失败就只能没有报告
                traceback_msg = f"{type(exc).__name__}: {exc}"
                bus.publish("report.fallback_failed", traceback_msg, project_id=project_id,
                            actor="Rabbit Master", level="error")
        db.x("UPDATE projects SET status=?, updated_at=? WHERE id=? AND status='Reviewing'",
             (status, db.now(), project_id))
        bus.publish(
            "project.finished",
            f"项目结束：{ok} 成功 / {failed} 失败" + ("，报告已生成" if report_id else ""),
            project_id=project_id,
            actor="Rabbit Master",
            level="info" if failed == 0 else "warn",
            payload={"completed": ok, "failed": failed, "report_id": report_id, "status": status},
        )
        db.audit("Rabbit Master", "project.finished", project_id, {"completed": ok, "failed": failed})


orchestrator = Orchestrator()


def bootstrap() -> None:
    db.init_db()
    registry.seed_default_agents()
    orchestrator.start()


def reset_running_state() -> None:
    """进程重启后，把上次残留的 Running 执行标记为中断，避免状态卡死。"""
    db.x("UPDATE executions SET status='Interrupted', finished_at=? WHERE status='Running'", (db.now(),))
    db.x(
        "UPDATE tasks SET status='Ready', updated_at=? WHERE status IN ('Assigned','Running','Retrying')",
        (db.now(),),
    )
    # 收尾中途崩溃的项目会停在 Reviewing；tick 只扫 Planning/Running/Reviewing，
    # 但 _finish_project 的原子抢占只认 Planning/Running —— 不拉回 Running 就永远收不了尾。
    db.x("UPDATE projects SET status='Running', updated_at=? WHERE status='Reviewing'", (db.now(),))
