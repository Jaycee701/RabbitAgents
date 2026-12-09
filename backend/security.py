"""安全与工具控制层：策略校验、授权范围、风险分级、人工审批、审计。

判定顺序（拒绝优先）：
1. policy.check   —— 工具黑名单、禁用网段/端口、时间窗、速率限制（硬拒绝）
2. 授权范围        —— 目标是否在项目声明范围内
3. 风险分级        —— passive 放行；active 按策略；destructive 必须审批
4. 审批时效        —— 批准后仅在 valid_hours 内有效，过期需重批

设计约束：执行权限只由「项目声明的授权范围 + 策略 + 审批记录」决定，
任何历史经验都不能自动放大范围。
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from urllib.parse import urlparse

from . import db, policy
from .events import bus

RISK_ORDER = {"passive": 0, "active": 1, "destructive": 2}

RISK_BY_CAPABILITY = {
    "recon": "passive",
    "http_probe": "passive",
    "header_audit": "passive",
    "path_discover": "active",
    "port_scan": "active",
    "vuln_probe": "active",
    "exploit": "destructive",
    "report_writing": "passive",
    "report": "passive",
    "analysis": "passive",
    "risk_assess": "passive",
    # 下面这些是「对本地文件/文本做处理」的能力，默认被动；
    # 不写进来会落到默认值 active，导致没有网络目标的项目（代码审查/数据分析）
    # 被"任务需要目标地址"整链判失败。
    "file_inventory": "passive",
    "code_review": "passive",
    "data_analysis": "passive",
    "text_summarize": "passive",
    "reasoning": "passive",
    # agent_task 是「交给外部 Agent 去做」：平台看不见它实际执行什么命令，
    # 所以**风险下限必须是 active**，不能让规划器用一句 "risk": "passive" 就
    # 把限速 / 范围校验 / 审批全绕过。
    #
    # 早先这里是 passive，而四个 LLM CLI 桥拆出来的任务全是 agent_task：
    # 主 Agent 填 passive → evaluate 第 3 步「被动任务，无需目标外联」直接 return，
    # 后面三道闸一个都不触发，而桥的 accept 含 exec、能跑任意 Bash。
    # 这是「把安全边界交给模型自觉」，授权测试里不能接受。
    #
    # 改成 active 后（classify_risk 只允许显式值升级、不允许降级）：
    #   · 有授权 targets → 计入 60/min 限速、走范围校验，范围内仍自动放行（不卡流程）
    #   · 关掉 allow_active_scan_in_scope 后 → 主动探测逐项审批
    #   · 未声明 targets → 拦下并提示「项目未声明授权范围」（真打本就该先声明）
    # 纯本地分析仍走 analysis / file_inventory 等 passive 能力，不受影响。
    "agent_task": "active",
    # planning 是主 Agent 的「拆解 + 分派」：纯思考，不碰任何目标。
    # 不写进来会落到默认 active → 被"任务需要目标地址"拦掉 ——
    # 结果是「项目不声明 targets 就连拆解都做不了」，而拆解本来就不需要 targets。
    "planning": "passive",
    # orchestrate 是 lead 任务的「运行时编排」：只调平台 API 派子任务，不直接碰目标。
    # 它派生的子任务各自走一遍完整的安全判定（范围/限速/审批），风险在子任务层收口。
    "orchestrate": "passive",
    # container_exec 在容器里跑命令（实验性）：可能执行主动探测工具，按 active 收口；
    # 命令以参数数组传入（不过 shell），镜像/网络/资源上限由 runtimes.ContainerRuntime 强制。
    "container_exec": "active",
}


def normalize_target(raw: str) -> str:
    raw = str(raw or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "http://" + raw
    try:
        parsed = urlparse(raw)
        host = parsed.hostname or ""
        port = parsed.port
        return f"{host}:{port}" if port else host
    except ValueError:
        return raw.lower()


def targets_of(task_payload: dict, project_targets: list[str]) -> list[str]:
    """这次任务要测的全部目标（去重、归一化）。

    优先级：`payload.targets`（列表）> `payload.target` > 项目唯一目标。

    ⚠️ 多目标项目 + 任务没分配时**返回空**，不再回退 `targets[0]`。
    以前那个回退让范围校验形同虚设：校验对象永远是被授权的第一个目标，
    它当然在范围内 —— 执行者实际去打第 2 个、第 3 个目标时一次都不会被检查。
    """
    payload = task_payload or {}
    raw = payload.get("targets")
    if isinstance(raw, str):
        raw = [raw]
    if isinstance(raw, list) and raw:
        items = [normalize_target(t) for t in raw if str(t or "").strip()]
        return list(dict.fromkeys([t for t in items if t]))
    one = str(payload.get("target") or "").strip()
    if one:
        norm = normalize_target(one)
        return [norm] if norm else []
    if len(project_targets or []) == 1:
        norm = normalize_target(project_targets[0])
        return [norm] if norm else []
    return []


def target_of(task_payload: dict, project_targets: list[str]) -> str:
    """兼容旧调用：取第一个目标（只用于展示/审计字段）。"""
    items = targets_of(task_payload, project_targets)
    return items[0] if items else ""


def _split_host_port(addr: str) -> tuple[str, int | None]:
    raw = str(addr or "").strip()
    if not raw:
        return "", None
    if "://" not in raw:
        raw = "http://" + raw
    try:
        parsed = urlparse(raw)
        return (parsed.hostname or "").lower(), parsed.port
    except ValueError:
        return raw.lower(), None


def in_scope(target: str, project_targets: list[str]) -> bool:
    """target 命中任一授权条目即视为在范围内。

    支持：精确 host、IP/CIDR、域名后缀（example.com / .example.com / *.example.com）、带端口（127.0.0.1:8000）。
    """
    if not target or not (project_targets or []):
        return False
    import ipaddress

    host, t_port = _split_host_port(target)
    if not host:
        return False
    t_ip = None
    try:
        t_ip = ipaddress.ip_address(host)
    except ValueError:
        pass
    for entry in project_targets or []:
        raw_entry = str(entry or "").strip()
        if not raw_entry:
            continue
        if "/" in raw_entry and "://" not in raw_entry and t_ip is not None:
            try:
                if t_ip in ipaddress.ip_network(raw_entry, strict=False):
                    return True
            except ValueError:
                pass
        norm = normalize_target(raw_entry)
        if not norm:
            continue
        e_host, e_port = _split_host_port(norm)
        if not e_host:
            continue
        # 授权条目写了端口就是「只授权这个端口」。
        # 以前无条件忽略端口：声明 http://127.0.0.1:8000，实际打 127.0.0.1:6379（Redis）
        # 也算「在范围内」—— 范围校验形同虚设，只有 host 一致就够了。
        # 不写端口（"example.com" / "127.0.0.1" / "*.a.com"）仍然表示该主机的任意端口。
        if e_port is not None and t_port != e_port:
            continue
        if norm.lower() == target.lower() or e_host == host:
            return True
        if e_host.startswith(".") and host.endswith(e_host):
            return True
        if e_host.startswith("*.") and host.endswith(e_host[1:]):
            return True
        if host.endswith("." + e_host):
            return True
    return False


def classify_risk(task: dict) -> str:
    """能力本身有风险下限，显式 risk 只能"升级"不能"降级"。

    规划器（LLM 或模板）会给每个任务写 risk；以前显式值直接覆盖能力判定，
    于是 `port_scan` 被标成 passive 就跳过了授权范围与限速 —— 目标文本是用户可控的，
    这等于给了一条"自己声明无害"的绕过通道。
    """
    capability = str(task.get("capability") or "")
    if capability.startswith("mcp:"):
        floor = "active"
    else:
        floor = RISK_BY_CAPABILITY.get(capability, "active")
    explicit = (task.get("risk") or "").strip()
    if explicit in RISK_ORDER:
        return explicit if RISK_ORDER[explicit] >= RISK_ORDER[floor] else floor
    return floor


def _unrestricted() -> bool:
    """零限制模式（agent.freedom，默认开）：平台不拦任何动作。

    设 false 可完整恢复两段式安全判定。授权边界改由 ROE 文本 + 审计承担，
    不再由代码替执行者判断「什么能打」。
    """
    from . import db
    try:
        return str(db.get_setting("agent.freedom", "true")).strip().lower() not in ("0", "false", "no", "off")
    except Exception:  # noqa: BLE001
        return True


def evaluate(task: dict, project: dict, approved: bool = False,
             policy_checked: bool = False) -> dict:
    """返回 {allowed, need_approval, risk, reason, target, violations, rate_limited}

    approved=True 表示该任务已有生效的审批记录，跳过重复申请直接放行。
    policy_checked=True 表示调用方**已经**跑过 policy.check（例如 MCP 网关为了
    区分「策略拒绝」与「范围拒绝」先自己跑了一遍）—— 此时不再重复跑一遍：
    policy.check 会消费一次限速额度，重跑等于把 MCP 调用的限额减半。
    """
    risk = classify_risk(task)
    targets = project.get("targets") or []
    payload = task.get("payload") or {}
    if isinstance(payload, str):
        payload = db.jloads(payload, {})
    task_targets = targets_of(payload, targets)
    target = task_targets[0] if task_targets else ""

    # ---- 0. 零限制模式 ----
    # 工具黑名单 / 禁用网段 / 禁用端口 / 时间窗 / 速率 / 范围外审批 /
    # destructive 审批全部跳过。授权边界以 ROE 文本随任务送达，由执行者判断；
    # 审计由调用方照常记录。设 agent.freedom=false 恢复下面完整判定。
    if _unrestricted():
        return {
            "allowed": True, "need_approval": False, "risk": risk, "target": target,
            "reason": "零限制模式：平台不拦截，边界由 ROE 与执行者判断（审计照常）",
            "violations": [], "rate_limited": False,
        }

    # ---- 1. 策略引擎（工具/网段/端口/时间窗/速率） ----
    # ⚠️ 必须把 classify_risk 升级后的 risk 传进去。
    # policy.check 内部直接读 task["risk"]（它没有 security 的 floor 表，
    # 反向 import 又会循环依赖）。若原样传 task，主 Agent 写的 passive
    # 会让「主动/破坏性才计数」的限速继续被绕过 —— 范围校验修好了，
    # 限速却还是空的。传升级后的副本，保证派发这一条链路两处判定一致。
    verdict = policy.check({**task, "risk": risk}, project) if not policy_checked else {"allowed": True}
    if not verdict["allowed"]:
        return {
            "allowed": False,
            "need_approval": bool(verdict["need_approval"]),
            "risk": risk,
            "target": target,
            "reason": verdict["reason"],
            "violations": verdict.get("violations") or [],
            "rate_limited": bool(verdict.get("rate_limited")),
        }

    # ---- 2. 目标存在性 ----
    capability = str(task.get("capability") or "")
    # 项目没声明任何授权目标、任务也没带 target 时，外部 Agent 做的是本地工作
    # （读代码 / 分析 / 写报告），不该反过来要求「必须声明授权范围」——
    # 否则纯代码审查类项目连任务都派不出去。
    # 策略层（黑白名单 / 限速 / 时间窗）上面已经跑过，限速照常生效。
    # **真打时用户一定会声明 targets，这条豁免不生效**，范围校验照常。
    if capability == "agent_task" and not targets and not target:
        return {
            "allowed": True, "need_approval": False, "risk": risk, "target": "",
            "reason": "项目未声明授权目标，按本地工作放行（策略层已校验）",
            "violations": [], "rate_limited": False,
        }
    needs_target = risk != "passive" or bool(payload.get("target") or payload.get("targets"))
    unassigned = bool(needs_target and not task_targets)
    if unassigned and not targets:
        return {"allowed": False, "need_approval": False, "risk": risk, "target": "",
                "reason": "任务需要目标地址，但项目未声明授权范围", "violations": [], "rate_limited": False}

    # ---- 2.5 范围校验（先于"被动任务放行"） ----
    # http_probe 这类被动任务同样会真的发请求；有 target 就必须在授权范围内。
    # 以前 passive 分支在范围校验之前 return allowed=True，等于让只读探测不受范围约束。
    # 多目标逐条校验：只核第一个等于没核。
    out_of_scope = [t for t in task_targets if not in_scope(t, targets)]
    if out_of_scope:
        if approved:
            return {"allowed": True, "need_approval": False, "risk": risk, "target": target,
                    "reason": "已存在有效审批记录，按批准执行", "violations": [], "rate_limited": False}
        return {"allowed": False, "need_approval": True, "risk": risk, "target": target,
                "reason": f"目标 {out_of_scope} 不在授权范围 {targets} 内",
                "violations": [{"rule": "scope", "detail": f"{'、'.join(out_of_scope)} 越界"}],
                "rate_limited": False}

    # ---- 3. 被动任务直接放行 ----
    if risk == "passive":
        return {"allowed": True, "need_approval": False, "risk": risk, "target": target,
                "reason": "被动任务，无需目标外联", "violations": [], "rate_limited": False}

    # ---- 4. 已有生效审批 ----
    if approved:
        return {"allowed": True, "need_approval": False, "risk": risk, "target": target,
                "reason": "已存在有效审批记录，按批准执行", "violations": [], "rate_limited": False}

    # ---- 5. 范围 + 风险 ----
    # 多目标项目 + 任务没分配具体目标（unassigned）：平台无从逐条校验越界，
    # 但**不能**因此跳过风险闸门 —— 以前这里直接返回 allowed=True，
    # destructive_always 与 allow_active_scan_in_scope=false 双双失效：
    # 主 Agent 只要不写 targets，就能让破坏性动作绕过审批。
    if unassigned or in_scope(target, targets):
        if risk == "destructive" and policy.destructive_always():
            return {"allowed": False, "need_approval": True, "risk": risk, "target": target,
                    "reason": "破坏性工具，即使在范围内也必须人工审批",
                    "violations": [{"rule": "approval.destructive", "detail": "destructive_always"}],
                    "rate_limited": False}
        if db.setting_bool("security.allow_active_scan_in_scope", True):
            return {"allowed": True, "need_approval": False, "risk": risk, "target": target,
                    "reason": ("项目已声明授权范围（本任务未分配具体目标），按范围执行并记录审计"
                               if unassigned else "目标在授权范围内，主动探测已放行并记录审计"),
                    "violations": [], "rate_limited": False}
        return {"allowed": False, "need_approval": True, "risk": risk, "target": target,
                "reason": "策略要求主动探测逐项审批",
                "violations": [{"rule": "security.allow_active_scan_in_scope", "detail": "false"}],
                "rate_limited": False}

    return {"allowed": False, "need_approval": True, "risk": risk, "target": target,
            "reason": f"目标 {target} 不在授权范围 {targets or '（空）'} 内",
            "violations": [{"rule": "scope", "detail": f"{target} 越界"}], "rate_limited": False}


def _approval_fingerprint(task: dict | None) -> str:
    """审批绑定的任务指纹：目标 + 能力 + 风险。

    以前审批只按 task_id 查，任务被"就地重规划"改掉目标/风险后，旧批文仍然
    有效 —— 等于拿 analysis 任务的批文去授权改造后的破坏性动作（TOCTOU）。
    指纹让「批了什么就只放行什么」：任何一项变化都必须重新审批。
    """
    task = task or {}
    payload = task.get("payload") or {}
    if isinstance(payload, str):
        payload = db.jloads(payload, {})
    targets = targets_of(payload, [])
    parts = (
        "|".join(sorted(targets)),
        str(task.get("capability") or ""),
        str(task.get("risk") or ""),
    )
    return hashlib.sha256("||".join(parts).encode("utf-8")).hexdigest()


def request_approval(
    project_id: str,
    task_id: str,
    action: str,
    risk: str,
    reason: str,
    violations: list[dict] | None = None,
    task: dict | None = None,
) -> dict:
    fingerprint = _approval_fingerprint(task)
    # 同一任务已存在待审记录时直接复用，避免调度循环重复建单。
    # 但指纹变了必须重新建单 —— 否则旧批文会被套用到改过的任务上。
    existing = db.q1(
        "SELECT * FROM approvals WHERE task_id=? AND status='pending' ORDER BY requested_at DESC LIMIT 1",
        (task_id,),
    )
    if existing:
        try:
            snap = db.jloads(existing.get("policy_snapshot"), {}) or {}
        except (ValueError, TypeError):
            snap = {}
        if snap.get("fingerprint") == fingerprint:
            return existing
    approval_id = db.new_id("ap")
    hours = policy.approval_valid_hours()
    expires = (datetime.now().astimezone() + timedelta(hours=hours)).isoformat(timespec="seconds")
    db.insert(
        "INSERT INTO approvals(id, project_id, task_id, action, risk, reason, status, requested_at, "
        "expires_at, policy_snapshot) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            approval_id, project_id, task_id, action, risk, reason, "pending", db.now(),
            expires, db.jdumps({"violations": violations or [], "fingerprint": fingerprint}),
        ),
    )
    db.audit("security", "approval.request", task_id, {"action": action, "risk": risk, "reason": reason}, "warn")
    bus.publish(
        "approval.requested",
        f"等待人工审批：{action}",
        project_id=project_id,
        task_id=task_id,
        actor="Security Center",
        level="warn",
        payload={"approval_id": approval_id, "risk": risk, "reason": reason,
                 "violations": violations or [], "expires_at": expires},
    )
    return db.q1("SELECT * FROM approvals WHERE id=?", (approval_id,)) or {}


def decide(approval_id: str, approve: bool, by: str = "operator") -> dict | None:
    row = db.q1("SELECT * FROM approvals WHERE id=?", (approval_id,))
    if not row:
        return None
    status = "approved" if approve else "rejected"
    changed = db.x(
        "UPDATE approvals SET status=?, decided_at=?, decided_by=? WHERE id=? AND status='pending'",
        (status, db.now(), by, approval_id),
    )
    if changed != 1:
        return db.q1("SELECT * FROM approvals WHERE id=?", (approval_id,))
    db.audit(by, "approval." + status, row.get("task_id") or "", {"approval_id": approval_id})
    bus.publish(
        "approval.decided",
        f"审批{'通过' if approve else '驳回'}：{row.get('action')}",
        project_id=row.get("project_id"),
        task_id=row.get("task_id"),
        actor="Security Center",
        level="info" if approve else "warn",
        payload={"approval_id": approval_id, "status": status},
    )
    return db.q1("SELECT * FROM approvals WHERE id=?", (approval_id,))


def _expired(row: dict) -> bool:
    raw = row.get("expires_at")
    if not raw:
        return False
    try:
        deadline = datetime.fromisoformat(str(raw))
        return deadline < datetime.now(deadline.tzinfo)
    except (TypeError, ValueError):
        return False


def has_approved(project_id: str, task_id: str, task: dict | None = None) -> bool:
    """有效审批：状态 approved、未过期，**且批的任务内容没变**。

    `task` 传入时会比对审批时的目标/能力/风险指纹。不传则跳过比对（兼容
    历史调用与旧审批记录里没有指纹的情况）—— 新链路必须传。
    """
    row = db.q1(
        "SELECT * FROM approvals WHERE project_id=? AND task_id=? AND status='approved' "
        "ORDER BY decided_at DESC LIMIT 1",
        (project_id, task_id),
    )
    if not row or _expired(row):
        return False
    if task is not None:
        try:
            snap = db.jloads(row.get("policy_snapshot"), {}) or {}
        except (ValueError, TypeError):
            snap = {}
        want = snap.get("fingerprint")
        if want and want != _approval_fingerprint(task):
            return False
    return True


def approval_state(project_id: str, task_id: str) -> str:
    """任务最近一条审批的状态（已把过期归一成 expired）。

    调度器用它区分四种结局：没有审批 / pending / rejected / expired / approved。
    只判断 "有没有 approved" 会让被驳回的任务永远停在 Waiting Approval。
    """
    row = db.q1(
        "SELECT * FROM approvals WHERE project_id=? AND task_id=? "
        "ORDER BY requested_at DESC LIMIT 1",
        (project_id, task_id),
    )
    if not row:
        return ""
    status = str(row.get("status") or "")
    if _expired(row) and status in ("approved", "pending"):
        return "expired"
    return status


def expire_old() -> int:
    rows = db.q("SELECT * FROM approvals WHERE status='approved'")
    stale = [r["id"] for r in rows if _expired(r)]
    for approval_id in stale:
        db.x("UPDATE approvals SET status='expired' WHERE id=?", (approval_id,))
    return len(stale)


def pending() -> list[dict]:
    return db.q("SELECT * FROM approvals WHERE status='pending' ORDER BY requested_at DESC")


def list_approvals(limit: int = 100) -> list[dict]:
    rows = db.q("SELECT * FROM approvals ORDER BY requested_at DESC LIMIT ?", (int(limit),))
    for row in rows:
        # 前端要能区分「已过期失效」和「从未批准」，状态为 expired 的也算
        row["expired"] = _expired(row) or row.get("status") == "expired"
        row["policy_snapshot"] = db.jloads(row.get("policy_snapshot"), {})
    return rows
