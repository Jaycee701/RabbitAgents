"""Decomposer：把 plan 落成任务树 + DAG 依赖，并写入版本记录。

任务的初始状态：
- 无前置依赖 -> Ready（可立即调度）
- 有前置依赖 -> Blocked（依赖完成后由调度器解锁）
"""
from __future__ import annotations

from .. import dag as dagmod
from .. import db
from ..events import bus

# 2026-11-12 起不再按能力分类预设交付物形态：主 Agent 在计划里写的
# `deliverable` 优先，缺失时统一给一个中性兜底。平台不替任务类型决定该交什么。
DEFAULT_DELIVERABLE_TEXT = "结论与可复核证据"

# 任务边允许的语义。
# depends_on 是默认（前置必须先完成）；其余三种表达「为什么会有这一步」。
EDGE_RELATIONS = ("depends_on", "derived_from", "yields", "proves")

# 死局收敛给下游打的标记。engine._tick_project 在「没有任何可推进任务」时
# 会把整批 Blocked 判 Failed，原因就写这个字符串。
#
# 为什么要有常量：这个字符串是「被级联判死」的唯一证据。上游补完之后要
# 靠它把下游救回来，而**不能**把自己失败的任务（502、超时）一起救活 ——
# 后者的重试由重试策略管，混在一起会让「真问题」被上游的成功掩盖。
CASCADE_FAIL = "上游任务失败，依赖无法满足，永久阻塞"


def _is_cascade_fail(row: dict) -> bool:
    """这条失败是不是「被上游连累」而不是它自己的问题。"""
    err = str(row.get("error") or "")
    return err == CASCADE_FAIL or err.startswith("上游任务失败")



def _guess_deliverable(capability: str = "") -> str:
    """缺省交付物。不再按 capability 查分类表，参数只为兼容调用方。"""
    return DEFAULT_DELIVERABLE_TEXT


# 能力研判的落库体积上限（字节）。超过就只留「名字 + 一句结论」：
# 研判是主 Agent 写给人看的长文，最多可能把 32 个 Agent 逐个写一遍，
# 而它会被逐任务写进 payload 并随每次 prompt 再发一次 —— N 份副本。
ASSESSMENT_PAYLOAD_LIMIT = 4096


def _compact_assessment(items):
    """能力研判入库前的体积封顶（短的可读原文不动）。"""
    if not isinstance(items, list):
        return items
    try:
        if len(db.jdumps(items).encode("utf-8")) <= ASSESSMENT_PAYLOAD_LIMIT:
            return items
    except (TypeError, ValueError):
        pass
    out = []
    for entry in items[:16]:
        if not isinstance(entry, dict):
            continue
        compact = {
            "name": str(entry.get("name") or ""),
            "assessment": str(entry.get("assessment") or "")[:240],
        }
        sources = entry.get("sources")
        if isinstance(sources, list) and sources:
            compact["sources"] = [str(s)[:200] for s in sources[:2]]
        out.append(compact)
    return out


def _relation_of(step: dict, dep_key: str) -> str:
    """推断一条依赖边的语义。

    计划里可以显式声明边的关系：
      - ``payload.depends_on_relations: {"step2": "derived_from"}``
      - 或在 ``payload.relations: {"step2": "yields"}``
    声明了就用声明的；没声明就是默认的 ``depends_on``（保持旧行为）。

    为什么要有语义边：只有 depends_on 时，看板只能回答「谁排在谁前面」，
    答不出「为什么会有这一步」—— 后者才是复盘与审计真正要的。
    """
    payload = step.get("payload") or {}
    for key in ("depends_on_relations", "relations"):
        mapping = payload.get(key)
        if isinstance(mapping, dict):
            rel = str(mapping.get(dep_key) or "").strip().lower()
            if rel in EDGE_RELATIONS:
                return rel
    return "depends_on"


def apply_plan(project: dict, plan: dict, reason: str = "initial",
               pause_for_confirm: bool = False) -> dict:
    """把计划写入任务表；返回 {task_ids, key_to_id, version, order}。

    整个落库过程放在**一个事务**里：任务行、依赖边、peers/lane、plan_versions
    必须同时可见。以前是三段自动提交，并发 claim 可能在依赖边写入前就抢走
    一个新 Ready 任务（顺序错乱），或看到「没有 peers」的半成品计划。

    ``pause_for_confirm=True`` 时，把项目置为 ``Paused``（方案待确认）也放在
    同一个事务里 —— 否则「任务已 Ready、项目还没暂停」的那一小段足够让
    拉取型 Worker 抢跑。
    """
    with db.tx():
        result = _apply_plan_locked(project, plan, reason)
        if pause_for_confirm:
            steps = len(plan.get("steps") or [])
            db.x("UPDATE projects SET status='Paused', paused_reason=?, updated_at=? WHERE id=?",
                 (f"方案待确认：已拆出 {steps} 个任务，确认后开始执行", db.now(), project["id"]))
        return result


def _apply_plan_locked(project: dict, plan: dict, reason: str = "initial") -> dict:
    """apply_plan 的实际实现（调用方负责事务边界）。"""
    project_id = project["id"]
    targets = project.get("targets") or []
    key_to_id: dict[str, str] = {}
    created: list[str] = []

    # 落库之前先把计划本身校验完：key 唯一、依赖存在、无环。
    # 以前是「先插入任务、再在 core 里检环」，一旦成环就留下一个 Planning 项目
    # 和一批孤儿任务 —— API 说"启动失败"，调度器却还在拾取它们。
    steps = list(plan.get("steps") or [])
    # 主 Agent 的显式分析产物。整份计划（含这两个字段）会存进 plan_versions.dag，
    # 同时逐任务写进 payload，事件流也会单独播一条 plan.analysis。
    analysis = str(plan.get("analysis") or "").strip()
    agent_assessment = plan.get("agent_assessment") or []
    keys = [str(step.get("key") or "") for step in steps]
    if any(not key for key in keys):
        raise RuntimeError("计划里有任务缺少 key")
    if len(set(keys)) != len(keys):
        raise RuntimeError("计划里有重复的任务 key")
    graph: dict[str, set[str]] = {key: set() for key in keys}
    for step, key in zip(steps, keys):
        for dep in step.get("depends_on") or []:
            if dep not in graph:
                raise RuntimeError(f"计划引用了不存在的任务依赖：{dep}")
            graph[key].add(str(dep))
    cycle = dagmod.detect_cycle(keys, graph)
    if cycle:
        raise RuntimeError("计划存在循环依赖：" + ", ".join(cycle))

    version = int((db.q1("SELECT MAX(version) AS v FROM plan_versions WHERE project_id=?", (project_id,)) or {}).get("v") or 0) + 1
    db.insert(
        "INSERT INTO plan_versions(project_id, version, reason, dag, created_at) VALUES(?,?,?,?,?)",
        (project_id, version, reason, db.jdumps(plan), db.now()),
    )

    # ---- 就地复用：重新规划不能凭空多出一批同名任务 ----
    # apply_plan 原本是纯追加：同一份计划再落一次，看板上就多一整套一模一样的
    # 节点，两批各跑一遍，报告也会重复计分。用户明确要求
    # 「直接在失败的任务里重新进行，不需要再加新的相同的任务」。
    # 认领顺序：先按 payload.plan_key（计划的稳定标识），再按标题兜底
    # （老任务没有 plan_key）；认领到的行就地重置后复用，id 不变。
    existing = db.q("SELECT * FROM tasks WHERE project_id=?", (project_id,))
    by_key: dict[str, dict] = {}
    by_title: dict[str, dict] = {}
    claimed: set[str] = set()
    for row in existing:
        pk = str((db.jloads(row.get("payload"), {}) or {}).get("plan_key") or "")
        if pk and pk not in by_key:
            by_key[pk] = row
        title = str(row.get("title") or "").strip()
        if title and title not in by_title:
            by_title[title] = row

    def _claim(step: dict) -> dict | None:
        """认领一条已有任务作为这一步的载体。认领顺序就是「有多确定是同一件事」。

        1. key 与标题都对上 —— 同一份计划里的同一步，确定；
        2. 只有标题对上 —— 主 Agent 重排时换了 key，事情还是那件事；
        3. 只有 key 对上 —— 同一计划槽位换了说法。宁可复用（就地改成新说法），
           也不要再插一条同名的：那正是「多出一批一模一样的节点」的来源。
        """
        key = str(step.get("key") or "")
        title = str(step.get("title") or "").strip()
        row = by_key.get(key)
        if row and row["id"] not in claimed and str(row.get("title") or "").strip() == title:
            return row
        row = by_title.get(title)
        if row and row["id"] not in claimed:
            return row
        row = by_key.get(key)
        if row and row["id"] not in claimed:
            return row
        return None

    reused = 0

    # 第一遍：建任务（能认领的就地重置）
    for index, step in enumerate(plan.get("steps") or []):
        task_id = db.new_id("tk")
        payload = dict(step.get("payload") or {})
        if targets and "target" not in payload and "targets" not in payload:
            # 单目标项目：把目标写进 payload，原生工具与范围校验都要用它。
            # 多目标项目：写**全量** targets 而不是只看第一个 ——
            # 以前无条件取 targets[0]，第 2 个目标起在任务里根本不出现，
            # 范围校验也就变成「拿第一个目标跟它自己比」。
            if len(targets) == 1:
                payload["target"] = str(targets[0])
            else:
                payload["targets"] = [str(t) for t in targets]
        payload["plan_key"] = step["key"]
        # 2026-11-12 起平台不再给任务打类型标签：旧的 payload.kind 一律清掉。
        payload.pop("kind", None)
        # 主 Agent 的整体分析与能力研判随每个任务送达，执行者能看懂
        # 「为什么有这一步、为什么是我」，也让整份分工在任务上下文里可追溯。
        # 体积封顶：analysis 是自由长文，研判可能把 32 个 Agent 全写一遍，
        # 原样逐任务落库 = 库里存 N 份 8KB/32KB 副本，每份都随 prompt 再发一次。
        if analysis:
            payload["plan_analysis"] = analysis[:2000]
        if agent_assessment:
            payload["agent_assessment"] = _compact_assessment(agent_assessment)
        if step.get("match_reason"):
            payload["match_reason"] = str(step["match_reason"])
        # 回写到 step：后面的「补同伴」一遍要读它。不回写的话，
        # 那一步会用旧 payload 覆盖库里已经补好 target 的记录。
        step["payload"] = payload
        status = "Ready" if not step.get("depends_on") else "Blocked"
        # 四要素落库：objective / constraints / deliverable / acceptance。
        # 没显式给就从描述里兜底 —— 宁可给个粗糙的验收标准，
        # 也好过留空让下游无从判断「这活算不算干完了」。
        objective = str(step.get("objective") or "").strip() or str(step.get("title") or "").strip()
        deliverable = str(step.get("deliverable") or "").strip()
        acceptance = str(step.get("acceptance") or "").strip()
        description = str(step.get("description") or "")
        if not deliverable:
            deliverable = _guess_deliverable(step.get("capability") or "analysis")
        if not acceptance:
            acceptance = "产出非空，且包含可复核的具体依据"
        # 「直接分配」：主 Agent 分析任务与各 Agent 优势后给出的执行者，
        # 落库时就写进 tasks.agent_id —— 任务一生成就有明确归属，界面和 API
        # 立刻能看到分给谁，而不是等某个 Worker 抢到之后才算。
        # 只信任真实存在的 Agent（名字解析在 agent_plan.parse 已做过一轮）。
        assigned_id = str(payload.get("assigned_agent") or "").strip() or None
        if assigned_id:
            from .. import registry as _registry  # 延迟导入避免环

            if not _registry.get_agent(assigned_id):
                assigned_id = None
        claimed_row = _claim(step)
        if claimed_row:
            # ---- 就地重置：复用这一行，不新建 ----
            # 已完成 / 正在跑的不动：重规划不该让已经交付的活再跑一遍，
            # 也不该把在飞的任务打回队列（那会让同一任务跑两遍）。
            task_id = claimed_row["id"]
            claimed.add(task_id)
            keep = claimed_row["status"] in ("Completed", "Running", "Assigned", "Reviewing")
            if not keep:
                db.x(
                    "DELETE FROM task_edges WHERE task_id=?", (task_id,)
                )  # 旧依赖由第二遍按新计划重建，否则会和新边叠成两条
                db.x(
                    "UPDATE tasks SET title=?, description=?, task_type=?, capability=?, "
                    "status=?, agent_id=?, current_execution_id='', priority=?, risk=?, "
                    "payload=?, output='', error='', attempts=0, meta=?, objective=?, "
                    "constraints=?, deliverable=?, acceptance=?, blocked_reason='', updated_at=? "
                    "WHERE id=?",
                    (
                        step["title"], description, plan.get("intent", "generic"),
                        step.get("capability", "analysis"), status, assigned_id,
                        max(1, 9 - index), step.get("risk", "passive"),
                        db.jdumps(payload),
                        db.jdumps({"plan_version": version, "order": index, "reused_from": reason}),
                        objective, db.jdumps(step.get("constraints") or []),
                        deliverable, acceptance, db.now(), task_id,
                    ),
                )
            elif assigned_id and str(claimed_row.get("agent_id") or "") != assigned_id:
                # 新计划想把这步改派给别人，但任务已完成/在飞：改派静默失效，
                # 用户会以为分工变了。显式留痕（不改库：不动已交付与在飞的工作）。
                bus.publish(
                    "plan.assign_rejected",
                    f"「{step.get('title') or step['key']}」新计划改派给 {assigned_id}，"
                    f"但任务当前状态为 {claimed_row['status']}，保留原执行者",
                    project_id=project_id, actor="Rabbit Master", level="warn",
                    payload={"task_id": task_id, "kept_agent": claimed_row.get("agent_id"),
                             "requested_agent": assigned_id, "status": claimed_row["status"]},
                )
            reused += 1
            key_to_id[step["key"]] = task_id
            created.append(task_id)
            continue
        task_id = db.new_id("tk")
        db.insert(
            "INSERT INTO tasks(id, project_id, parent_id, title, description, task_type, capability, status, "
            "agent_id, priority, risk, payload, output, error, attempts, meta, objective, constraints, "
            "deliverable, acceptance, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                task_id,
                project_id,
                None,
                step["title"],
                description,
                plan.get("intent", "generic"),
                step.get("capability", "analysis"),
                status,
                assigned_id,
                max(1, 9 - index),
                step.get("risk", "passive"),
                db.jdumps(payload),
                "",
                "",
                0,
                db.jdumps({"plan_version": version, "order": index}),
                objective,
                db.jdumps(step.get("constraints") or []),
                deliverable,
                acceptance,
                db.now(),
                db.now(),
            ),
        )
        key_to_id[step["key"]] = task_id
        created.append(task_id)

    # 第二遍：建边
    for step in plan.get("steps") or []:
        task_id = key_to_id[step["key"]]
        for dep_key in step.get("depends_on") or []:
            dep_id = key_to_id.get(dep_key)
            if dep_id:
                db.x(
                    "INSERT OR IGNORE INTO task_edges(task_id, depends_on, relation) VALUES(?,?,?)",
                    (task_id, dep_id, _relation_of(step, dep_key)),
                )

    # 第三遍：给并行节点补上「同伴在做什么」。
    # 多路并行的关键：每个外部 Agent 得知道旁边还有谁、各自负责哪一块，
    # 否则它们会交出几乎一样的内容，汇总时无从对比 —— 那是假并行。
    lanes = [s for s in (plan.get("steps") or []) if (s.get("payload") or {}).get("lane")]
    if len(lanes) > 1:
        for step in lanes:
            others = [
                f"{o['key']}（{o.get('payload', {}).get('lane_label') or o.get('title')}）"
                for o in lanes
                if o["key"] != step["key"]
            ]
            # ⚠️ 必须基于库里**已落好的** payload 合并，不能从 step 重建：
            # 第一遍补进去的 target / plan_key / kind 只在库里，step["payload"]
            # 里没有。重建会把这些字段冲掉 —— 表现为「任务没有目标地址」，
            # 原生工具直接判失败（lane 一上线就会踩到）。
            row = db.q1("SELECT payload FROM tasks WHERE id=?", (key_to_id[step["key"]],))
            payload = db.jloads((row or {}).get("payload"), {}) or {}
            payload.update({k: v for k, v in (step.get("payload") or {}).items()})
            payload["peers"] = "、".join(others)
            payload["lane_count"] = len(lanes)
            # deliverable 写清楚要交什么，交汇时才知道缺哪块
            payload.setdefault(
                "deliverable",
                f"第 {payload.get('lane')} 路（{payload.get('lane_label')}）的结论与证据",
            )
            db.x(
                "UPDATE tasks SET payload=?, updated_at=? WHERE id=?",
                (db.jdumps(payload), db.now(), key_to_id[step["key"]]),
            )

    # 复用场景下，被复用的步骤可能「前置早就完成了」（例如重规划时第一阶段
    # 已交付）。只按 depends_on 一律写 Blocked 会让这些任务白等到下一个 tick，
    # 甚至因为项目已收尾而永远没人解锁 —— 落完边立刻按真实依赖状态纠正一次。
    refresh_blocked(project_id)

    merged: dict[str, set[str]] = {tid: set() for tid in created}
    for row in db.q(
        "SELECT task_id, depends_on FROM task_edges WHERE task_id IN (SELECT id FROM tasks WHERE project_id=?)",
        (project_id,),
    ):
        merged.setdefault(row["task_id"], set()).add(row["depends_on"])
    cycle = dagmod.detect_cycle(created, merged)

    db.x("UPDATE projects SET status='Planning', mode=?, updated_at=? WHERE id=?", (plan.get("mode", "agent"), db.now(), project_id))
    bus.publish(
        "plan.created",
        f"计划 v{version} 已生成：{len(created)} 个任务（{plan.get('mode')} 模式）"
        + (f"，其中 {reused} 个沿用原有任务" if reused else ""),
        project_id=project_id,
        actor="Rabbit Master",
        payload={
            "version": version,
            "summary": plan.get("summary", ""),
            "mode": plan.get("mode"),
            "task_count": len(created),
            "reused": reused,
            "cycle": cycle or [],
        },
    )
    db.audit("Rabbit Master", "plan.created", project_id, {"version": version, "tasks": len(created), "mode": plan.get("mode")})
    return {
        "task_ids": created,
        "key_to_id": key_to_id,
        "version": version,
        "cycle": cycle,
        # 复用了几条 / 新建了几条：重新规划时看板要能说清「没有多出来一批」。
        "reused": reused,
        "created": len(created) - reused,
    }


def _descendants(project_id: str, task_id: str) -> set[str]:
    """这个任务的全部下游（传递闭包，不含自己）。"""
    edges = db.q(
        "SELECT task_id, depends_on FROM task_edges WHERE task_id IN "
        "(SELECT id FROM tasks WHERE project_id=?)",
        (project_id,),
    )
    children: dict[str, list[str]] = {}
    for row in edges:
        children.setdefault(row["depends_on"], []).append(row["task_id"])
    seen: set[str] = set()
    queue = list(children.get(task_id, []))
    while queue:
        cur = queue.pop()
        if cur in seen:
            continue
        seen.add(cur)
        queue.extend(children.get(cur, []))
    return seen


def revive_after_success(project_id: str, task_id: str) -> dict:
    """上游**完成**了，把被它连累的下游就地拉回可执行。

    与 `revive_dependents` 的分工
    ----------------
    - `revive_dependents`：上游**被重新排队**时调用。那时上游还没跑，
      下游一律退回 Blocked 等着，属于「先别判死」。
    - `revive_after_success`：上游**真的跑成功了**时调用。此时下游里
      紧邻的那一层可以直接 Ready，再下游仍是 Blocked（等它自己的前置）。

    为什么必须有它
    ----------
    死局收敛把下游判成 `Failed: 上游任务失败，依赖无法满足，永久阻塞`。
    只靠人工点「重排」或自动重发才会把下游退回来 —— 如果上游是正常跑完的
    （桥重连后自然成功、或用户补跑），**没有任何代码管下游**。
    用户看到的就是「上游绿了，下游一片红」，只能一个个手点重排。

    就地复用
    ----
    只改状态与原因，**不动 id、标题、payload、边**。用户明确要求
    「在失败的任务里重新进行，不需要再加新的相同的任务」—— 重建一套
    同 id 语义的新任务会让看板出现两批同名节点，报告也会重复计分。

    返回 {"revived": n, "unlocked": n, "reopened": bool}。
    """
    result = {"revived": 0, "unlocked": 0, "reopened": False}
    desc = _descendants(project_id, task_id)
    for tid in desc:
        row = db.q1("SELECT * FROM tasks WHERE id=?", (tid,))
        if not row or row["status"] != "Failed" or not _is_cascade_fail(row):
            continue
        # 连带清掉上一轮残留的等待/退避标记：不清的话，复活后第一次派发
        # 会拿着旧时间戳立刻判超时，表现为「刚救活又红」。
        meta = db.jloads(row.get("meta"), {}) or {}
        for key in ("no_agent", "no_agent_since", "retry_after", "waiting_claim", "replan_requested"):
            meta.pop(key, None)
        changed = db.x(
            "UPDATE tasks SET status='Blocked', error='', blocked_reason=?, attempts=0, "
            "agent_id=NULL, current_execution_id='', meta=?, updated_at=? "
            "WHERE id=? AND status='Failed'",
            ("等待前置完成后自动恢复", db.jdumps(meta), db.now(), tid),
        )
        if changed == 1:
            result["revived"] += 1
    # 依赖已满足的那一层直接 Ready（再下游继续 Blocked，由它自己的前置决定）
    result["unlocked"] = refresh_blocked(project_id)
    if result["revived"] or result["unlocked"]:
        reopened = _reopen_for_work(project_id)
        result["reopened"] = reopened
        bus.publish(
            "task.revived",
            f"前置完成，{result['revived']} 个被级联判死的下游已就地恢复"
            + (f"，{result['unlocked']} 个解锁待派发" if result["unlocked"] else ""),
            project_id=project_id,
            task_id=task_id,
            actor="Orchestrator",
            payload={"revived": result["revived"], "unlocked": result["unlocked"],
                     "reopened": reopened},
        )
    return result


# 项目已收尾但又有活可干时的可恢复状态。Cancelled 不在其中 ——
# 取消是用户的明确决定，不能因为某个上游完成就偷偷把项目拉回运行。
_REOPENABLE = ("Completed", "Failed", "Partially Completed")


def _reopen_for_work(project_id: str) -> bool:
    """项目已经收尾、但下游被救活了 → 拉回 Running，让调度器重新接管。"""
    row = db.q1("SELECT status FROM projects WHERE id=?", (project_id,))
    if not row or row["status"] not in _REOPENABLE:
        return False
    marks = ",".join("?" for _ in _REOPENABLE)
    changed = db.x(
        f"UPDATE projects SET status='Running', paused_reason='', updated_at=? "
        f"WHERE id=? AND status IN ({marks})",
        (db.now(), project_id, *_REOPENABLE),
    )
    if changed == 1:
        bus.publish(
            "project.resumed",
            "下游已恢复执行，项目重新进入调度",
            project_id=project_id,
            actor="Orchestrator",
        )
        return True
    return False


def revive_dependents(project_id: str, task_id: str) -> int:
    """把「因为这件事失败而被级联判死」的下游任务退回 Blocked。

    死局收敛（engine._tick_project）在没有可推进任务时，会把整批 Blocked 直接
    判 Failed —— 那是对的，否则项目永远挂在 Running。但那个判断是**当时**成立：
    一旦上游被重新排队（人工点「重新排队」，或平台自动重发），下游其实又活了。

    不把它们退回来，用户看到的是「上游重跑成功了，下游却还是失败」，
    只能手工一个个点重新排队 —— 这正是「失败了为什么不能自动重新发」
    的最后一段断点。

    只退**确实依赖这个任务**的（传递闭包），不碰无关分支。

    注意这里退的是**所有** Failed 下游，不筛选失败原因：上游既然要重跑，
    下游之前是什么原因红的都不重要了 —— 先退回去等，跑完再看。
    （成功后那一步更严，见 `revive_after_success`：只救被级联判死的。）
    """
    seen = _descendants(project_id, task_id)
    if not seen:
        return 0
    revived = 0
    for tid in seen:
        changed = 0
        row = db.q1("SELECT meta FROM tasks WHERE id=? AND status='Failed'", (tid,))
        if row:
            rmeta = db.jloads(row.get("meta"), {}) or {}
            for k in ("no_agent", "no_agent_since", "retry_after", "replan_requested"):
                rmeta.pop(k, None)
            changed = db.x(
                "UPDATE tasks SET status='Blocked', error='', attempts=0, agent_id=NULL, "
                "current_execution_id='', blocked_reason='等待上游重新执行', meta=?, "
                "updated_at=? WHERE id=? AND status='Failed'",
                (db.jdumps(rmeta), db.now(), tid),
            )
        if changed == 1:
            revived += 1
    if revived:
        bus.publish(
            "task.revived",
            f"上游重新排队，{revived} 个下游任务回到等待队列",
            project_id=project_id,
            task_id=task_id,
            actor="Orchestrator",
            payload={"revived": revived},
        )
    return revived


def refresh_blocked(project_id: str) -> int:
    """依赖已满足的 Blocked 任务转 Ready。返回解锁数量。"""
    tasks = db.q("SELECT * FROM tasks WHERE project_id=?", (project_id,))
    deps = dagmod.build_edges(db.q("SELECT task_id, depends_on FROM task_edges WHERE task_id IN (SELECT id FROM tasks WHERE project_id=?)", (project_id,)))
    by_id = {t["id"]: t for t in tasks}
    unlocked = 0
    for task in tasks:
        if task["status"] != "Blocked":
            continue
        # 编排 lead 的 Blocked 不是「等依赖」，是「等分支回传」：
        # 它的解锁由 engine._orchestration_sweep 负责。这里翻成 Ready 只会
        # 让 _dispatch 的 await_children 守卫把它挡回去，来回空转。
        meta = db.jloads(task.get("meta"), {}) or {}
        if meta.get("await_children"):
            continue
        ok = True
        pending: list[str] = []
        for dep in deps.get(task["id"], ()):
            parent = by_id.get(dep)
            if parent and parent["status"] != "Completed":
                ok = False
                pending.append(parent["title"] or dep)
        if not ok:
            # 写明「在等谁」——。
            # 任务卡在 Blocked 而看不出原因时，用户只能猜；
            # 这一行字就能省掉一轮排查。
            reason = f"等待前置完成：{'、'.join(pending)}"
            if task.get("blocked_reason") != reason:
                db.x(
                    "UPDATE tasks SET blocked_reason=? WHERE id=? AND status='Blocked'",
                    (reason, task["id"]),
                )
            continue
        if ok:
            # 条件更新：另一个 tick 可能已经把任务派出去（Assigned/Running），
            # 无条件写 Ready 会把在跑的任务打回队列，Worker 能再领一次，同一任务跑两遍。
            changed = db.x(
                "UPDATE tasks SET status='Ready', updated_at=?, blocked_reason='' "
                "WHERE id=? AND status='Blocked'",
                (db.now(), task["id"]),
            )
            if changed != 1:
                continue
            unlocked += 1
            bus.publish(
                "task.unblocked",
                f"依赖已满足，解锁：{task['title']}",
                project_id=project_id,
                task_id=task["id"],
                actor="Orchestrator",
                payload={"title": task["title"]},
            )
    return unlocked
