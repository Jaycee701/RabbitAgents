"""分布式 Worker（拉取模式）。

与本地执行的区别：Orchestrator 不主动调用 Worker，Worker 自己来 claim。
好处是 Worker 可以在 NAT / 防火墙后面，平台也不需要知道它的地址；
代价是平台不知道它什么时候来取，所以 claim 必须是原子抢占，不能靠"先查后写"。

安全上有一点必须说清：claim 之前照样要过 security.evaluate。
否则「换个入口拿任务」就成了绕过审批的后门，整个策略/审批层就白做了。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from . import config, db, quota, registry, retry_policy, security
from .events import bus

# 心跳超时用 registry 里的同一个常量 —— 两处各写一份的话，
# 改了一边忘了另一边，就会出现「worker 判离线、agent 还判在线」的分裂状态。
HEARTBEAT_TIMEOUT = registry.PULL_HEARTBEAT_TIMEOUT

# 任务租约的宽限秒数：claim 时发租约（task_timeout + grace），
# 执行期间心跳续约。grace 的作用是容忍最后一次心跳与租约到期之间的小间隙，
# 避免「心跳明明还有效、租约刚过线就被回收」的边界抖动。
LEASE_GRACE = 30

# 主 Agent 与普通 Worker 一视同仁：它主动 claim 就能领活，
# 平台不再替它判断「要不要让给别人」，因此不需要兜底提示去重状态。


def _lease_deadline(timeout: int) -> str:
    """租约到期时间戳（与 last_heartbeat 同一套 ISO8601 本地时区格式）。"""
    return (datetime.now().astimezone()
            + timedelta(seconds=int(timeout) + LEASE_GRACE)).isoformat(timespec="milliseconds")


def _renew_leases(worker_id: str, execution_ids: list[str]) -> int:
    """心跳顺延本 Worker 名下 Running 执行的租约。

    只更新 agent_id 归属校验过的行 —— 乱报别人的 execution_id 续不了租，
    也不能把过期回收的执行复活（status='Running' 条件兜底）。
    """
    timeout = db.setting_int("orchestrator.task_timeout", 120)
    until = _lease_deadline(timeout)
    renewed = 0
    for eid in list(execution_ids)[:32]:  # 上限防恶意超长列表
        if not isinstance(eid, str) or not eid:
            continue
        renewed += db.x(
            "UPDATE executions SET lease_until=? WHERE id=? AND agent_id=? AND status='Running'",
            (until, eid, worker_id),
        )
    return renewed


# ---------------- 登记 ----------------
def register(name: str, capabilities: list[str] | None = None, endpoint: str = "",
             max_concurrency: int = 2, affinity: str = "",
             accept: list[str] | str = "", strengths: str = "",
             skills: list[str] | str = "") -> dict:
    """登记一个拉取型 Worker。

    2026-11-12 起平台不再给 Agent 打能力标签：`capabilities` / `affinity` /
    `skills` 三个参数仅作为兼容垫片保留，**一律忽略、不入库、不参与任何匹配**。
    任务归谁完全由主 Agent 整体分析任务、研判各 Agent 能力后分配决定；
    平台在这里只记录客观事实：并发上限、accept 权限边界、自然语言能力自述。

    - accept：终端 CLI 能执行的动作类（read/write/exec 的子集），仍是派发与
      领取两处的安全硬边界（只读终端不会被派去跑扫描）——这是授权约束，不是分类；
    - strengths：擅长什么（自由文本），与平台实测战绩一起进主 Agent 的规划
      花名册供它自行研判，平台不解析、不建词表、不打分。
    """
    name = (name or "").strip()
    if not name:
        raise ValueError("name 必填")
    # DB 列有 NOT NULL DEFAULT '[]'，保留空数组即可，不再写任何能力标签。
    caps: list[str] = []
    meta: dict = {"max_concurrency": int(max_concurrency)}
    if accept:
        acc = accept if isinstance(accept, list) else [x for x in str(accept).split(",")]
        acc = sorted({str(a).strip().lower() for a in acc if str(a).strip()})
        bad = [a for a in acc if a not in ("read", "write", "exec")]
        if bad:
            raise ValueError(f"accept 只允许 read/write/exec，收到：{','.join(bad)}")
        meta["accept"] = acc
    if str(strengths or "").strip():
        meta["strengths"] = str(strengths).strip()[:500]
    # 同名 Worker 必须只有一条记录：重复注册走「更新档案」而不是再插一行。
    # 为什么不能插新行：桥每次启动都会注册一次，若这里不去重，
    # 用户在「Agent 池」里就会看到 4 个终端变 8 条、12 条，
    # 而且其中一些是永远离线的僵尸行 —— 分不清哪个才是在跑的那个。
    # （桥侧的 load_worker 本来就会复用，但直接调 API 的调用方没有这层保护。）
    existing = db.q1("SELECT id FROM workers WHERE name=? ORDER BY created_at LIMIT 1",
                     (name[:60],))
    if existing:
        worker_id = existing["id"]
        db.x("UPDATE workers SET status='online', last_heartbeat=?, endpoint=?, capabilities=?, meta=? "
             "WHERE id=?",
             (db.now(), endpoint[:300], db.jdumps(caps), db.jdumps(meta), worker_id))
        # agents 行同步档案：花名册（describe_roster）读的是 agents.meta
        registry.update_agent(
            worker_id,
            capabilities=caps,
            endpoint=endpoint[:300],
            max_concurrency=max(1, int(max_concurrency)),
            status="online",
            meta={"runtime": "pull-worker", **meta},
        )
        bus.publish("worker.registered",
                    f"Worker 档案已更新：{name}", actor="operator",
                    payload={"worker_id": worker_id,
                             "accept": meta.get("accept") or [],
                             "strengths": bool(meta.get("strengths")), "reused": True})
        db.audit("operator", "worker.update", worker_id,
                 {"name": name, "accept": meta.get("accept") or [],
                  "reused": True})
        return get(worker_id) or {}
    worker_id = db.new_id("wk")
    db.insert(
        "INSERT INTO workers(id, name, endpoint, kind, status, last_heartbeat, inflight, capabilities, meta, created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (worker_id, name[:60], endpoint[:300], "pull", "online", db.now(), 0, db.jdumps(caps),
         db.jdumps(meta), db.now()),
    )
    # 同时登记为 Agent，复用既有评分/指标/展示链路；kind=remote 表示只能被 claim，不能被 push
    registry.register_agent(
        agent_id=worker_id,
        name=name,
        kind="remote",
        capabilities=caps,
        tools=[],
        endpoint=endpoint,
        max_concurrency=max(1, int(max_concurrency)),
        status="online",
        meta={"runtime": "pull-worker", **meta},
    )
    bus.publish("worker.registered", f"Worker 上线：{name}", actor="operator",
                payload={"worker_id": worker_id, "accept": meta.get("accept") or [],
                         "strengths": bool(meta.get("strengths"))})
    db.audit("operator", "worker.register", worker_id,
             {"name": name, "accept": meta.get("accept") or [],
              "strengths": bool(meta.get("strengths"))})
    return get(worker_id) or {}


def get(worker_id: str) -> dict | None:
    row = db.q1("SELECT * FROM workers WHERE id=?", (worker_id,))
    return parse(row) if row else None


def parse(row: dict) -> dict:
    item = dict(row)
    item["capabilities"] = db.jloads(item.get("capabilities"), [])
    item["meta"] = db.jloads(item.get("meta"), {})
    return item


def list_workers() -> list[dict]:
    sweep_stale()
    return [parse(r) for r in db.q("SELECT * FROM workers ORDER BY created_at")]


def remove(worker_id: str) -> bool:
    worker = get(worker_id)
    if not worker:
        return False
    agent = registry.get_agent(worker_id) or {}
    was_master = (agent.get("role") or "worker") == "master"
    with db.tx() as c:
        # 与 registry.unregister_agent 同一口径：删之前先把「在飞」收拾干净，
        # 否则它领走的任务永远停在 Assigned/Running（没人回报、也不再被派），
        # current_execution_id 还指着一条永远不会结束的执行记录。
        c.execute("UPDATE executions SET status='Interrupted', finished_at=? "
                  "WHERE agent_id=? AND status='Running'", (db.now(), worker_id))
        c.execute(
            "UPDATE tasks SET status='Ready', agent_id=NULL, current_execution_id='', updated_at=? "
            "WHERE agent_id=? AND status IN ('Assigned','Running','Retrying')",
            (db.now(), worker_id),
        )
        c.execute("UPDATE tasks SET agent_id=NULL WHERE agent_id=?", (worker_id,))
        c.execute("DELETE FROM agent_metrics WHERE agent_id=?", (worker_id,))
        c.execute("DELETE FROM agents WHERE id=? AND kind='remote'", (worker_id,))
        c.execute("DELETE FROM workers WHERE id=?", (worker_id,))
        if was_master:
            # 主 Agent 被移除：清掉下属的悬空归属
            c.execute("UPDATE agents SET parent_id='' WHERE parent_id=?", (worker_id,))
    bus.publish("worker.removed", "Worker 已移除", actor="operator", payload={"worker_id": worker_id})
    if was_master:
        bus.publish(
            "agent.master_removed",
            f"主 Agent「{worker.get('name')}」已被移除，当前没有主 Agent",
            actor="operator",
            level="warn",
            payload={"agent_id": worker_id, "name": worker.get("name")},
        )
        db.audit("operator", "agent.master_removed", worker_id, {"name": worker.get("name")})
    return True


def heartbeat(worker_id: str, inflight: int | None = None,
              max_concurrency: int | None = None,
              accept=None, strengths: str | None = None,
              inflight_ids: list[str] | None = None,
              skills=None) -> dict | None:
    """刷新心跳。`max_concurrency` 给了就顺手同步上。

    `skills` 是历史遗留的兼容参数，2026-11-12 起忽略 —— 平台不再有技能标签。

    为什么需要同步：Worker 的并发上限存在 `workers.meta` 里，而这份 meta 是
    **首次注册时**写下的。桥每次启动都复用同名 Worker（避免库里堆重复记录），
    复用时不更新 meta —— 于是用户在「Agent 池」把并发调到 3、桥也用
    `--concurrency 3` 起了，平台这边上限仍卡在首次那个值（常见是 1）。
    表现是：主 Agent 拆出三个并行步骤，桥也想并行，但平台只放行一个，
    另外两个在 Ready 排队到「等待可用 Agent 超时」。

    `accept` / `strengths`（能力档案）同理：桥改了 bridges.json 重启后，
    复用的老 Worker 行也必须把新档案同步进 workers.meta 与 agents.meta，
    否则主 Agent 的规划花名册永远看到旧档案。

    `inflight_ids`（可选）是 Worker 正在执行的 execution_id 列表：
    对应执行的任务租约（claim 时写入 executions.lease_until）随心跳顺延。
    Worker 领了活却再无心跳/续约，Supervisor 按租约到期回收任务重新派发。
    """
    worker = get(worker_id)
    if not worker:
        return None
    db.x("UPDATE workers SET status='online', last_heartbeat=?, inflight=? WHERE id=?",
         (db.now(), int(inflight or 0), worker_id))
    # 租约续期放在最前面：这是心跳里最要紧的一件事，
    # 档案同步（下面那些）慢一步无所谓，租约过期任务就被人抢走了。
    if inflight_ids:
        _renew_leases(worker_id, inflight_ids)
    profile_changed = False
    meta = db.jloads(worker.get("meta"), {}) or {}
    if max_concurrency is not None:
        try:
            cap = max(1, min(32, int(max_concurrency)))
        except (TypeError, ValueError):
            cap = 0
        if cap:
            if int(meta.get("max_concurrency") or 0) != cap:
                meta["max_concurrency"] = cap
                profile_changed = True
                registry.update_agent(worker_id, max_concurrency=cap)
    if accept is not None:
        if isinstance(accept, list):
            acc = sorted({str(a).strip().lower() for a in accept if str(a).strip()})
        elif str(accept).strip():
            acc = sorted({str(a).strip().lower() for a in str(accept).split(",") if a.strip()})
        else:
            acc = []
        bad = [a for a in acc if a not in ("read", "write", "exec")]
        if not bad and acc and meta.get("accept") != acc:
            meta["accept"] = acc
            profile_changed = True
    if strengths is not None and str(strengths).strip():
        text = str(strengths).strip()[:500]
        if meta.get("strengths") != text:
            meta["strengths"] = text
            profile_changed = True
    # 旧的 skills 档案若还残留（老库直接升级），顺手清掉，不留分类痕迹。
    if meta.pop("skills", None) is not None or meta.pop("affinity", None) is not None:
        profile_changed = True
    if profile_changed:
        db.x("UPDATE workers SET meta=? WHERE id=?", (db.jdumps(meta), worker_id))
        # agents.meta 是主 Agent 花名册（describe_roster）的数据源，必须同步
        agent_row = registry.get_agent(worker_id) or {}
        registry.update_agent(worker_id, meta={"runtime": "pull-worker", **meta})
    registry.update_agent(worker_id, status="online")
    return get(worker_id)


def sweep_stale() -> int:
    """心跳超时的 Worker 标离线；同时把对应 Agent 置离线，避免本地调度选中它。"""
    cutoff = datetime.now().astimezone() - timedelta(seconds=HEARTBEAT_TIMEOUT)
    stale: list[str] = []
    for row in db.q("SELECT id, last_heartbeat FROM workers WHERE status!='offline'"):
        try:
            last = datetime.fromisoformat(str(row.get("last_heartbeat") or ""))
        except (TypeError, ValueError):
            stale.append(row["id"])
            continue
        if last < cutoff:
            stale.append(row["id"])
    for worker_id in stale:
        db.x("UPDATE workers SET status='offline' WHERE id=?", (worker_id,))
        registry.update_agent(worker_id, status="offline")
    return len(stale)


# ---------------- 拉取 ----------------
def _prefer_window_open(until: str) -> bool:
    """指名保护期是否还没过。

    `meta.prefer_until` 由 create_child_task 写入（默认 30 秒）。解析失败一律
    当作"已过期"，宁可让任务正常流转，也不要因为一条脏 meta 把任务冻住。
    """
    if not until:
        return False
    try:
        return datetime.now(timezone.utc) < datetime.fromisoformat(until)
    except (ValueError, TypeError):
        return False


def _deps_ready(task_id: str) -> bool:
    rows = db.q("SELECT depends_on FROM task_edges WHERE task_id=?", (task_id,))
    for row in rows:
        parent = db.q1("SELECT status FROM tasks WHERE id=?", (row["depends_on"],))
        if not parent or parent["status"] != "Completed":
            return False
    return True


def _serves(capabilities: list[str], capability: str) -> bool:
    """兼容垫片：恒为可服务。

    2026-11-12 起平台不再按能力标签判断「这个 Worker 能不能接这类活」。
    归谁由主 Agent 的 assigned_agent 分配决定，能不能领由在线 / 并发 /
    accept 安全边界 / 预指派守卫决定。保留签名只为不打断既有调用方。
    """
    return True


def _serves_as(worker: dict, capability: str, is_master: bool) -> bool:
    """兼容垫片：同上，恒为可服务；元任务归属由 claim 的分配与预指派守卫兜住。"""
    return True


def _lane_of(task: dict) -> int:
    """取任务的 lane 编号（多 Agent 协同时用来分工）；没有 lane 返回 0。"""
    payload = db.jloads(task.get("payload"), {}) or {}
    try:
        return int(payload.get("lane") or 0)
    except (TypeError, ValueError):
        return 0


def _lane_matches(worker: dict, task: dict, lane_owners: dict[int, str]) -> bool:
    """这个 lane 该不该由这个 Worker 来做。

    2026-11-12 起不再有 affinity 标签：这里只做「同一路别被两个人重复做」
    的客观判断，不再用任何分类标签挑人。分工归谁由主 Agent 分配决定。
    """
    lane = _lane_of(task)
    if lane <= 0:
        return True
    owner = lane_owners.get(lane)
    if owner and owner != worker["id"]:
        return False
    return True


def _lane_owners(project_id: str) -> dict[int, str]:
    """本项目里每个 lane 当前归谁（已 Assigned/Running 的 agent_task 节点）。"""
    owners: dict[int, str] = {}
    rows = db.q(
        "SELECT t.id AS tid, t.payload AS payload, t.agent_id AS aid FROM tasks t "
        "WHERE t.project_id=? AND t.status IN ('Assigned','Running','Reviewing','Waiting Approval','Retrying')",
        (project_id,),
    )
    for row in rows:
        payload = db.jloads(row.get("payload"), {}) or {}
        try:
            lane = int(payload.get("lane") or 0)
        except (TypeError, ValueError):
            continue
        if lane > 0 and row.get("aid"):
            owners[lane] = row["aid"]
    return owners


def _match_score(worker: dict, task: dict, task_meta: dict, kind_hist: dict | None = None) -> float:
    """同轮可接任务之间的优先级。只影响先做哪个，不影响能不能接。

    2026-11-12 起**只认主 Agent 的匹配结果**，不再有 skills / affinity / kind /
    按类别统计战绩这一套平台分类评分：
      +10  主 Agent 分配（payload.assigned_agent == 本 Worker）
      +5   lead 偏好（meta.prefer_executor == 本 Worker）
    没分配的任务同分，按创建顺序先到先得。
    `kind_hist` 是历史遗留的兼容参数，已忽略。
    """
    payload = db.jloads(task.get("payload"), {}) or {}
    score = 0.0
    if str(payload.get("assigned_agent") or "") == worker["id"]:
        score += 10.0
    if str(task_meta.get("prefer_executor") or "") == worker["id"]:
        score += 5.0
    return score


def _project_workspace(project_id: str):
    """项目专属工作目录：data/workspaces/<project_id>/，用前建好。"""
    ws = config.DATA_DIR / "workspaces" / str(project_id)
    try:
        ws.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return ws


def _mcp_servers_of(project: dict) -> list[str]:
    """项目勾选的 MCP Server 名单（永远返回 list，别把 JSON 文本漏给桥）。"""
    raw = project.get("mcp_servers")
    if isinstance(raw, str):
        raw = db.jloads(raw, [])
    return [str(x) for x in (raw or []) if str(x).strip()] if isinstance(raw, list) else []


def claim(worker_id: str, limit: int = 30) -> dict | None:
    """原子抢占一个可执行任务。返回 None 表示当前没有活可干。"""
    worker = get(worker_id)
    if not worker:
        raise ValueError("Worker 未注册")
    # 先刷新一遍别的 Worker 的心跳状态，再做角色判断。
    # 不刷新的话，一个已经退出的桥会继续以「在线」身份挡住别人的派发
    # （见 registry._sync_pull_status 的说明）。这里频率低，写库没问题。
    sweep_stale()
    heartbeat(worker_id)

    # 端点已被熔断（连续失败达阈值）就不该继续领活：否则重试策略里的
    # circuit_open 只是一行死代码，坏掉的桥会一直把任务领走再失败。
    if retry_policy.circuit_open(str(worker.get("endpoint") or "")):
        return None

    # 并发上限必须在平台侧兜住：桥只是客户端，它愿意 claim 多少次都不该由它说了算。
    # 以前这里不看 max_concurrency，一个 Worker 能把整个项目一次领空 —— 多 Agent
    # 协同退化成单 Agent 串行，project_max_parallel 也形同虚设。
    #
    # ⚠️ 上限取自**两个地方**，缺一不可：
    #   - `meta.max_concurrency`：桥注册时自己声明的；
    #   - agents 表的 max_concurrency 列：用户在界面上设的。
    # 早先只读 meta，而桥注册时不带这个键，于是上限恒为 1 ——
    # 用户在「Agent 池」把并发调到 3，平台视而不见，
    # 主 Agent 拆出的并行步骤只能排队到「等待可用 Agent 超时」。
    # 现在以 Agent 表为准（用户可见、可改），meta 仅作为显式覆盖。
    meta = worker.get("meta") or {}
    worker_cap = 0
    agent_row = registry.get_agent(worker_id) or {}
    try:
        worker_cap = int(agent_row.get("max_concurrency") or 0)
    except (TypeError, ValueError):
        worker_cap = 0
    if worker_cap <= 0:
        try:
            worker_cap = int(meta.get("max_concurrency") or 0)
        except (TypeError, ValueError):
            worker_cap = 0
    worker_cap = max(1, worker_cap)
    worker_inflight = (db.q1(
        "SELECT COUNT(*) AS n FROM tasks WHERE agent_id=? AND status IN ('Assigned','Running')",
        (worker_id,),
    ) or {}).get("n", 0)
    if worker_inflight >= worker_cap:
        return None
    project_cap = max(1, db.setting_int("orchestrator.project_max_parallel", 3))
    project_busy: dict[str, int] = {}
    # 扫描窗口要明显大于返回上限：下面还要在 Python 层做 retry_after / 指派 /
    # accept / 依赖 等过滤，只取 30 条时，前面 30 条都不可领就等于队尾任务被
    # 永久饿死（实测多项目并行时出现过）。
    scan = max(int(limit), 200)

    # 非活跃项目里的「纯问答」任务也要能被领走（2026-11-20：任务结束后继续追问）。
    # 这类任务不改项目状态、不触发收尾，所以不会被 tick 卡住；但 claim 原先只扫
    # 活跃项目，消息会永久饿死 —— 这里单独放一条口子，只认 chat_only 标记。
    candidates = db.q(
        "SELECT t.* FROM tasks t JOIN projects p ON p.id = t.project_id "
        "WHERE t.status='Ready' AND (p.status IN ('Planning','Running','Reviewing') "
        "OR (p.status NOT IN ('Planning','Running','Reviewing') "
        "    AND EXISTS (SELECT 1 FROM json_each(t.meta) WHERE key='chat_only' "
        "               AND value IN ('true', 1)))) "
        "ORDER BY t.priority DESC, t.created_at LIMIT ?", (int(scan),)
    )
    quota_cache: dict[str, bool] = {}
    # 两轮扫描：第一轮只挑「主 Agent 分配 / lead 偏好」的，第二轮放宽
    # （宁可做不完美的活，也别让任务饿死）。同轮内按 _match_score 排序，
    # 而它现在只认主 Agent 的匹配结果 —— 平台不再用任何分类标签选人。
    for strict in (True, False):
        lane_cache: dict[str, dict[int, str]] = {}
        eligible: list[tuple[float, int, dict, dict, dict, dict]] = []
        for order, row in enumerate(candidates):
            task = db.parse_task(row)
            capability = str(task.get("capability") or "")
            # 能力标签匹配已移除：这里不再判断「这个 Worker 声明过哪类能力」。
            # 归谁只看主 Agent 的 assigned_agent；下面是安全边界与客观状态。
            task_payload = db.jloads(task.get("payload"), {}) or {}
            task_meta = task.get("meta") or {}
            if task_meta.get("retry_after"):
                try:
                    until = datetime.fromisoformat(str(task_meta.get("retry_after")))
                    if datetime.now(until.tzinfo) < until:
                        continue
                except (TypeError, ValueError):
                    pass
            # 失败过的 Worker 不再硬塞同一任务：失败重试时必须能换人。
            # （由 engine 在拉取型任务失败后写入 meta.excluded_agents。）
            if worker_id in [str(x) for x in (task_meta.get("excluded_agents") or [])]:
                continue
            # 终端能力边界（accept）硬过滤，两轮都不放宽：
            # 边界是安全约束不是偏好 —— 放宽轮的「宁可做不完美的活」
            # 不能变成「让只读终端去跑扫描」。
            # needs 是主 Agent 在计划里给这一步声明的最低权限（agent_task
            # 类任务的能力名看不出 exec/read），同样两轮都卡。
            if not registry.accepts_action(worker, capability,
                                           need_action=str(task_payload.get("needs") or "")):
                continue
            # 主 Agent / lead 分配的执行者，拉取 Worker 同样要尊重：
            # - 主 Agent 指派（payload.assigned_agent）：指名者在线时别人不许抢
            #   （两轮都不行）；指名者离线/不存在则按未指名处理，任务有兜底 ——
            #   否则分配一个已下线的终端等于让任务永久饿死。
            # - lead 偏好（meta.prefer_executor）：只在前半段让路 —— 严格轮里
            #   非偏好者先跳过，给偏好终端一个窗口；放宽轮大家一起抢。
            named = str(task_payload.get("assigned_agent") or "")
            if named and named != worker_id:
                named_row = registry.get_agent(named)
                if named_row and named_row.get("status") in registry.ONLINE_STATES:
                    continue
            prefer = str(task_meta.get("prefer_executor") or "")
            # 两轮扫描的语义改为「先按主 Agent 的匹配结果，再兜底」：
            # 严格轮只接匹配结果指向本 Worker 的任务；未分配、或分配给已离线的终端
            # 终端的任务留到放宽轮，避免任务饿死。平台不再用分类标签选人。
            #
            # 指名偏好（meta.prefer_executor）必须配保护期，否则等于没有：
            # 严格轮和放宽轮是同一次 claim 请求里背靠背执行的，指名者只要比
            # 别的 Worker 晚一次轮询，放宽轮就直接把活抢走了（实测指名 Codex，
            # 实际被 Claude Code 领走）。保护期内非指名者两轮都不许接；
            # 过了保护期说明指名者多半离线，才放行兜底。
            if prefer and prefer != worker_id:
                if strict:
                    continue
                if _prefer_window_open(str(task_meta.get("prefer_until") or "")):
                    continue
            # 预指派的任务只给被指派者。规划任务就属于这类：
            # 它是主 Agent 的职责，让别的 Worker 领走会得到一个「不是我该做的活」。
            # 注意 agent_id 可能为空：分支回传时 _orchestration_sweep 会把它清成 NULL，
            # 好让任务重新进调度。这时必须退回 payload.assigned_agent 判断，
            # 否则主 Agent 永远领不回自己的汇总任务（`None != worker_id` 恒真）。
            if task_meta.get("preassigned"):
                owner = task.get("agent_id") or named
                if owner != worker_id:
                    continue
            # 元任务归属不再靠 capability 分类判断：规划任务已被上面的
            # preassigned 守卫覆盖，汇总任务由主 Agent 的 assigned_agent 决定。
            if not _deps_ready(task["id"]):
                continue
            project = db.q1("SELECT * FROM projects WHERE id=?", (task["project_id"],))
            if not project:
                continue
            project["targets"] = db.jloads(project.get("targets"), [])

            pid = project["id"]
            if worker_inflight >= worker_cap:
                break
            # 预算熔断：Paused 项目不该再被 Worker 领活，否则"暂停"只是不派发，
            # 桥还在继续烧 CPU/token，而项目永远收不了尾。
            if pid not in quota_cache:
                quota_cache[pid] = quota.check(pid)["exhausted"]
            if quota_cache[pid]:
                continue
            busy = project_busy.get(pid)
            if busy is None:
                busy = (db.q1(
                    "SELECT COUNT(*) AS n FROM tasks WHERE project_id=? AND status IN ('Assigned','Running')",
                    (pid,),
                ) or {}).get("n", 0)
                project_busy[pid] = busy
            if busy >= project_cap:
                continue
            if pid not in lane_cache:
                lane_cache[pid] = _lane_owners(pid)
            # 明确指派优先于 lane 互斥：主 Agent 点名给谁，谁就该能领。
            # lane 只是它顺手写的「分路分组」，不该变成「同组任务必须串行」的锁。
            # 2026-11-13 实测：三个不同任务都标 lane=1，dsh 占住后 pi 空闲也领不到，
            # Ready 卡了几分钟只刷 agent.waiting。
            named_here = str(task_payload.get("assigned_agent") or "") == worker_id
            if not named_here:
                if strict and not _lane_matches(worker, task, lane_cache[pid]):
                    continue
                if not strict:
                    # 放宽轮：只保证不抢别人已经领的 lane
                    lane = _lane_of(task)
                    owner = lane_cache[pid].get(lane)
                    if lane > 0 and owner and owner != worker_id:
                        continue

            # 走到这里 = 本轮可接（安全门在结算阶段过，只有被选中的任务才产生审批副作用）
            eligible.append((_match_score(worker, task, task_meta),
                             order, task, task_meta, row, project))

        if not eligible:
            continue
        eligible.sort(key=lambda x: (-x[0], x[1]))
        for _score, _order, task, task_meta, row, project in eligible:
            decision = security.evaluate(
                task, project, approved=security.has_approved(project["id"], task["id"], task)
            )
            if not decision["allowed"]:
                if decision.get("rate_limited"):
                    continue
                if decision["need_approval"]:
                    security.request_approval(
                        project["id"], task_id=task["id"], action=task.get("capability") or "execute",
                        risk=decision["risk"], reason=decision["reason"],
                        violations=decision.get("violations"), task=task,
                    )
                    db.x("UPDATE tasks SET status='Waiting Approval', updated_at=? WHERE id=? AND status='Ready'",
                         (db.now(), task["id"]))
                    bus.publish("task.waiting_approval", f"「{task['title']}」等待审批：{decision['reason']}",
                                project_id=project["id"], task_id=task["id"], actor="Security Center", level="warn")
                else:
                    db.x("UPDATE tasks SET status='Failed', error=?, updated_at=? WHERE id=? AND status='Ready'",
                         (decision["reason"], db.now(), task["id"]))
                    bus.publish("task.blocked", f"「{task['title']}」被安全策略拒绝：{decision['reason']}",
                                project_id=project["id"], task_id=task["id"], actor="Security Center", level="error")
                continue

            attempt = int(task.get("attempts") or 0) + 1
            execution_id = db.new_id("ex")

            # ---- 模型复核门（与 push 路径 engine._dispatch 同一条线）----
            # 默认关（enabled=False）时零开销；开启后拉取型 Worker 也必须过这道门，
            # 否则「把 CLI 桥接进来」就成了绕过模型复核的后门。
            try:
                from . import reviewgate as _rg
                if (_rg.enabled() and decision.get("risk") in ("active", "destructive")
                        and not security.has_approved(project["id"], task["id"], task)):
                    verdict = _rg.review_and_log(
                        task, action=task.get("capability") or "execute",
                        reason=decision.get("reason") or "",
                        violations=decision.get("violations"), project=project,
                    )
                    if verdict.get("decision") == _rg.DENY:
                        db.x("UPDATE tasks SET status='Failed', error=?, updated_at=? "
                             "WHERE id=? AND status='Ready'",
                             (f"复核拒绝：{verdict.get('comment') or '（无说明）'}", db.now(), task["id"]))
                        bus.publish("task.review_denied",
                                    f"「{task['title']}」被复核拒绝：{(verdict.get('comment') or '')[:120]}",
                                    project_id=project["id"], task_id=task["id"],
                                    actor="Security Reviewer", level="error")
                        continue
                    if verdict.get("decision") == _rg.ASK:
                        security.request_approval(
                            project["id"], task_id=task["id"],
                            action=task.get("capability") or "execute",
                            risk=decision["risk"],
                            reason=f"复核要求人工确认：{verdict.get('comment') or ''}",
                            violations=decision.get("violations"), task=task,
                        )
                        db.x("UPDATE tasks SET status='Waiting Approval', updated_at=? "
                             "WHERE id=? AND status='Ready'", (db.now(), task["id"]))
                        bus.publish("task.waiting_approval",
                                    f"「{task['title']}」复核要求人工确认",
                                    project_id=project["id"], task_id=task["id"],
                                    actor="Security Reviewer", level="warn")
                        continue
            except Exception as exc:  # noqa: BLE001 - 复核本身坏了不该拦住院派发
                bus.publish("task.review_error",
                            f"「{task['title']}」复核失败，按放行继续：{type(exc).__name__}",
                            project_id=project["id"], task_id=task["id"],
                            actor="Security Reviewer", level="warn")
            # 任务租约：领走即计时（task_timeout + 宽限），执行期间心跳续约。
            # Worker 领活后失联（桥崩溃/断网）不再让任务傻等平台超时，
            # Supervisor 按租约到期回收；反过来只要租约有效，CLI 跑再久
            # 也不会被 120s 平台超时误杀 —— 两头的问题一起解决。
            task_timeout = db.setting_int("orchestrator.task_timeout", 120)
            lease_until = _lease_deadline(task_timeout)
            # 原子抢占 + 执行记录：只有仍处于 Ready 的那一方能抢到。
            # 和 engine._dispatch 用同一套条件更新语义，避免两边各抢一次。
            with db.tx() as c:
                # 容量复核必须和抢占在同一个事务里：上面看到的计数是事务外的
                # 快照，两个并发 /claim 会同时通过检查、一起超额领走任务。
                now_cap = c.execute(
                    "SELECT COUNT(*) AS n FROM tasks WHERE agent_id=? "
                    "AND status IN ('Assigned','Running')", (worker_id,),
                ).fetchone()["n"]
                if int(now_cap or 0) >= worker_cap:
                    continue
                now_busy = c.execute(
                    "SELECT COUNT(*) AS n FROM tasks WHERE project_id=? "
                    "AND status IN ('Assigned','Running')", (project["id"],),
                ).fetchone()["n"]
                if int(now_busy or 0) >= project_cap:
                    continue
                cur = c.execute(
                    "UPDATE tasks SET status='Assigned', agent_id=?, attempts=?, error='', "
                    "current_execution_id=?, updated_at=? WHERE id=? AND status='Ready'",
                    (worker_id, attempt, execution_id, db.now(), task["id"]),
                )
                if cur.rowcount != 1:
                    continue
                c.execute(
                    "INSERT INTO executions(id, task_id, project_id, agent_id, attempt, status, started_at, "
                    "latency_ms, output, error, meta, worker_id, lease_until) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (execution_id, task["id"], project["id"], worker_id, attempt, "Running", db.now(), 0, "", "",
                     db.jdumps({"mode": "pull"}), worker_id, lease_until),
                )
            lane = _lane_of(task)
            bus.publish("task.claimed", f"Worker {worker['name']} 领取「{task['title']}」（第 {attempt} 次）",
                        project_id=project["id"], task_id=task["id"], actor=worker["name"],
                        payload={"worker_id": worker_id, "execution_id": execution_id, "attempt": attempt,
                                 "lane": lane or None})
            # 会话续传：同任务前几次尝试若留下过 session_id（CLI 会话），
            # 随 job 带回去 —— 桥在重试时 --resume 接上原会话，不用从零再来。
            prev_session_id = ""
            for row in db.q(
                "SELECT meta FROM executions WHERE task_id=? AND id<>? ORDER BY started_at DESC LIMIT 5",
                (task["id"], execution_id),
            ):
                m = db.jloads(row.get("meta"), {}) or {}
                sid = str(m.get("session_id") or "")
                if sid:
                    prev_session_id = sid
                    break
            # 拉模式的桥也要拿到和推模式**完全相同**的作业上下文：
            # ROE / 凭据 / 上游结论 / 过程线索 / 工具准则 / 方法论 playbook。
            # 以前这些只在 engine._context（推模式）里注入，四个 CLI 桥走 claim
            # 时只拿到一句任务描述 —— 等于让外部 Agent 在没有交战规则、
            # 没有上游证据、没有方法论的情况下干活。
            # 局部导入避免 workers <-> engine 的循环依赖（report() 同款做法）。
            from .engine import orchestrator as _orch

            try:
                job_context = _orch._context(task)
            except Exception:  # noqa: BLE001 - 上下文是增强信息，取不到不该让 claim 失败
                job_context = {}
            return {
                "execution_id": execution_id,
                "attempt": attempt,
                "prev_session_id": prev_session_id or None,
                "lease": {"until": lease_until, "seconds": task_timeout + LEASE_GRACE},
                "project": {"id": project["id"], "name": project.get("name"),
                            "goal": project.get("goal"), "targets": project["targets"],
                            # 项目勾了哪些 MCP Server 必须带给桥：执行端要据此把
                            # 「Burp 现在能怎么用」写进提示词。漏了这个字段，
                            # 桥读 project.mcp_servers 永远是空 → 提示词里没有 MCP 段
                            # → 勾了 MCP 等于没勾（2026-11-19 用户实测反馈）。
                            "mcp_servers": _mcp_servers_of(project),
                            # 每个项目一个独立工作目录：执行者写的脚本、抓的页面、
                            # 生成的证据都落这里，不再污染代码仓库根目录
                            # （2026-11-13 实测：23 个 t*.py + 6 份 evidence 混在
                            #  bridges.json / run.py 旁边，不同任务还互相覆盖）。
                            "workspace": str(_project_workspace(project["id"]))},
                "task": {
                    "id": task["id"],
                    "title": task["title"],
                    "description": task.get("description"),
                    "capability": task.get("capability"),
                    "payload": task.get("payload") or {},
                    "risk": task.get("risk"),
                    # 结构化契约：目标 / 交付物 / 验收标准 / 约束。
                    # 外部 Agent 拿到这些才知道「做到什么程度算完」，
                    # 而不是只能对着描述猜。
                    "objective": task.get("objective") or "",
                    "deliverable": task.get("deliverable") or "",
                    "acceptance": task.get("acceptance") or "",
                    "constraints": db.jloads(task.get("constraints"), []) or [],
                    "timeout": task_timeout,
                },
                "context": job_context,
            }
    return None


def report(worker_id: str, task_id: str, execution_id: str, result: dict) -> dict:
    """Worker 回报执行结果。审查与状态迁移复用 Orchestrator，不在网关里另写一套。"""
    from .engine import orchestrator

    worker = get(worker_id)
    if not worker:
        raise ValueError("Worker 未注册")
    execution = db.q1("SELECT * FROM executions WHERE id=?", (execution_id,))
    if not execution:
        raise ValueError("执行记录不存在")
    if execution["task_id"] != task_id:
        raise ValueError("execution_id 与 task_id 不匹配")
    if execution.get("agent_id") != worker_id:
        # 别人的执行记录不能被冒名上报：否则任意注册一个 Worker 就能把
        # 别的 Agent 的任务改写为 Completed，成功指标也记错人。
        raise ValueError("该执行记录不属于本 Worker")
    if execution.get("status") != "Running":
        raise ValueError(f"执行已结束（{execution.get('status')}），迟到的回报被忽略")
    heartbeat(worker_id)
    outcome = orchestrator.settle_remote(task_id, execution_id, result if isinstance(result, dict) else {})
    return outcome


def summary() -> dict:
    workers = list_workers()
    return {
        "workers": workers,
        "online": sum(1 for w in workers if w["status"] == "online"),
        "total": len(workers),
        "heartbeat_timeout": HEARTBEAT_TIMEOUT,
    }
