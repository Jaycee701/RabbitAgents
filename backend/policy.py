"""策略引擎（P7）：工具白名单、目标网段/端口黑名单、执行时间窗、速率限制。

与 security.py 的分工：
- policy  管「能不能用这个工具、在什么时候、对哪些段、多快」
- security 管「有没有授权、要不要人批、批了没有」
两者串联：policy 先做硬拒绝，再交给 security 判定审批。
"""
from __future__ import annotations

import ipaddress
import json
import threading
import time
from collections import defaultdict, deque
from datetime import datetime
from urllib.parse import urlparse

from . import db

DEFAULT_POLICY: dict = {
    "tools": {
        # 2026-11-10 零限制：默认黑名单为空。
        # 以前这里连 shell / reverse_shell / ddos 都写死硬拒，等于平台替 Agent
        # 判断「什么工具没正当用途」。现在一概不拦 —— 授权边界靠 ROE 文本 + 审计。
        # 需要在特定项目收紧时，在设置页写 security.policy 的 tools.deny 即可。
        "deny": [],
        "allow": [],
        "deny_hint": "黑名单非空时命中直接拒绝；白名单非空时只放行白名单内的能力",
    },
    "targets": {
        # 零限制：不再默认禁用任何网段 / 端口。
        # 以前硬禁 169.254.0.0/16，结果 skills/web-vuln.md 又叫 Agent 测
        # SSRF 元数据地址 —— 平台自己左手叫测、右手拦，已一并去掉。
        "deny_cidr": [],
        "allow_cidr": [],
        "deny_ports": [],
        "deny_suffix": [],
    },
    "window": {"enabled": False, "days": [1, 2, 3, 4, 5, 6, 7], "start": "00:00", "end": "23:59"},
    # 主动动作的速率上限（每项目每分钟）。0 = 不限速。
    # 2026-11-09：默认改成 0 —— 限速只该在「目标扛不住」时由策略显式开启，
    # 不该默认把 Agent 的逐参数验证/爆破卡在 60、120 次/分钟上。
    "rate": {"active_per_minute": 0},
    # 破坏性动作：默认也走「授权范围」判定，不再强制逐项人工审批。
    # 范围内 + 已有书面授权 = 可以做；范围外仍然要审批。
    # 想回到「哪怕在范围内也必须人批」就把这里设回 true（或调 security.allow_active_scan_in_scope）。
    "approval": {"valid_hours": 24, "destructive_always": False},
}


def _deep_merge(base: dict, patch: dict) -> dict:
    out = json.loads(json.dumps(base))
    for key, value in (patch or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_policy() -> dict:
    raw = db.get_setting("security.policy", "") or ""
    if not raw.strip():
        return json.loads(json.dumps(DEFAULT_POLICY))
    try:
        return _deep_merge(DEFAULT_POLICY, json.loads(raw))
    except (TypeError, ValueError):
        return json.loads(json.dumps(DEFAULT_POLICY))


def save_policy(patch: dict) -> dict:
    policy = _deep_merge(load_policy(), patch or {})
    db.set_setting("security.policy", json.dumps(policy, ensure_ascii=False))
    db.audit("operator", "policy.update", "", patch or {})
    return policy


# ---------------- 速率限制 ----------------
class RateLimiter:
    """按项目的滑动窗口计数，只统计主动/破坏性动作。"""

    def __init__(self) -> None:
        self._hits: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def consume(self, project_id: str, limit_per_minute: int) -> bool:
        if limit_per_minute <= 0:
            return True
        now = time.time()
        with self._lock:
            window = self._hits[project_id]
            while window and now - window[0] > 60:
                window.popleft()
            if len(window) >= limit_per_minute:
                return False
            window.append(now)
            return True

    def usage(self, project_id: str) -> int:
        now = time.time()
        with self._lock:
            window = self._hits.get(project_id) or deque()
            while window and now - window[0] > 60:
                window.popleft()
            return len(window)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


limiter = RateLimiter()


# ---------------- 目标解析 ----------------
def _host_port(target: str) -> tuple[str, int | None]:
    target = (target or "").strip()
    if not target:
        return "", None
    if "://" not in target:
        target = "http://" + target
    try:
        parsed = urlparse(target)
        return (parsed.hostname or "").lower(), parsed.port
    except ValueError:
        return "", None


def _ip_of(host: str):
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _in_cidrs(ip, cidrs: list[str]) -> str | None:
    if ip is None:
        return None
    for entry in cidrs or []:
        try:
            if ip in ipaddress.ip_network(str(entry).strip(), strict=False):
                return str(entry)
        except ValueError:
            continue
    return None


def _suffix_hit(host: str, suffixes: list[str]) -> str | None:
    for entry in suffixes or []:
        item = str(entry).strip().lstrip("*").lstrip(".").lower()
        if item and (host == item or host.endswith("." + item)):
            return str(entry)
    return None


# ---------------- 时间窗 ----------------
def _in_window(window: dict, now: datetime | None = None) -> tuple[bool, str]:
    if not window.get("enabled"):
        return True, ""
    now = now or datetime.now()
    days = [int(d) for d in window.get("days") or []]
    if days and now.isoweekday() not in days:
        return False, f"今天是周{now.isoweekday()}，不在允许执行日 {days} 内"
    try:
        start = datetime.strptime(str(window.get("start", "00:00")), "%H:%M").time()
        end = datetime.strptime(str(window.get("end", "23:59")), "%H:%M").time()
    except ValueError:
        return True, ""
    current = now.time()
    if start <= end:
        ok = start <= current <= end
    else:  # 跨天窗口，例如 22:00 - 06:00
        ok = current >= start or current <= end
    if ok:
        return True, ""
    return False, f"当前 {current.strftime('%H:%M')} 不在允许执行窗口 {window.get('start')}-{window.get('end')}"


# ---------------- 主判定 ----------------
def check(task: dict, project: dict, now: datetime | None = None) -> dict:
    """返回 {allowed, need_approval, reason, violations, rate_limited, risk}"""
    policy = load_policy()
    capability = str(task.get("capability") or "generic")
    risk = str(task.get("risk") or "passive")
    payload = task.get("payload")
    if isinstance(payload, str):
        payload = db.jloads(payload, {})
    payload = payload or {}
    target = str(payload.get("target") or ((project.get("targets") or [""])[0] if project.get("targets") else ""))
    host, port = _host_port(target)

    violations: list[dict] = []

    # 1) 工具黑白名单
    deny_tools = [str(t).lower() for t in (policy["tools"].get("deny") or [])]
    allow_tools = [str(t).lower() for t in (policy["tools"].get("allow") or [])]
    cap_lower = capability.lower()
    # mcp:<server>:<tool> 的「短名」也要参与黑名单匹配：
    # 否则 deny 里写了 shell / exploit，用户仍能在 MCP 侧无阻拦地调用同名工具。
    cap_short = cap_lower.rsplit(":", 1)[-1] if cap_lower.startswith("mcp:") else cap_lower

    def _blocked(name: str) -> bool:
        return cap_lower == name or cap_lower.startswith(name + ".") or cap_short == name

    if any(_blocked(d) for d in deny_tools):
        return {
            "allowed": False, "need_approval": False, "risk": risk, "rate_limited": False,
            "reason": f"工具 {capability} 在策略黑名单中，禁止执行",
            "violations": [{"rule": "tools.deny", "detail": capability}],
        }
    if allow_tools and not any(_blocked(a) for a in allow_tools):
        violations.append({"rule": "tools.allow", "detail": f"{capability} 不在工具白名单"})

    # 2) 目标网段 / 端口 / 域名后缀
    # 必须逐条检查全部目标：security.targets_of 优先取 payload.targets（复数），
    # 而这里以前只读 payload.target（单数）—— 把禁用 IP 塞进 targets、target
    # 留干净值即可绕过。现在两者统一口径，不过滤任何一条。
    from .security import targets_of as _targets_of  # 延迟导入，避免循环依赖
    all_targets = _targets_of(payload, project.get("targets") or []) or [target]
    allow_cidr = policy["targets"].get("allow_cidr") or []
    target_ports: set[int] = set()
    for one_target in all_targets:
        one_host, one_port = _host_port(one_target)
        if one_port is not None:
            target_ports.add(one_port)
        ip = _ip_of(one_host)
        hit = _in_cidrs(ip, policy["targets"].get("deny_cidr") or [])
        if hit:
            return {
                "allowed": False, "need_approval": False, "risk": risk, "rate_limited": False,
                "reason": f"目标 {one_host} 落在禁用网段 {hit}",
                "violations": [{"rule": "targets.deny_cidr", "detail": hit}],
            }
        if allow_cidr and ip is not None and not _in_cidrs(ip, allow_cidr):
            violations.append({"rule": "targets.allow_cidr", "detail": f"{one_host} 不在白名单网段内"})
        suffix = _suffix_hit(one_host, policy["targets"].get("deny_suffix") or [])
        if suffix:
            violations.append({"rule": "targets.deny_suffix", "detail": suffix})

    deny_ports = {int(p) for p in (policy["targets"].get("deny_ports") or []) if str(p).isdigit()}
    raw_scan_ports = payload.get("ports")
    if isinstance(raw_scan_ports, int):
        scan_ports = [raw_scan_ports]
    elif isinstance(raw_scan_ports, str):
        scan_ports = [int(p.strip()) for p in raw_scan_ports.split(",") if p.strip().isdigit()]
    elif isinstance(raw_scan_ports, (list, tuple, set)):
        scan_ports = [int(p) for p in raw_scan_ports if str(p).isdigit()]
    else:
        scan_ports = []
    # 端口扫描是「发现」动作，不是「攻击」动作：连一下 22/3389 看开不开，
    # 是每一次常规暴露面测绘的必需步骤。把它判成违规，等于逼用户为每个目标
    # 手工批一次，最后大家只会去关掉 deny_ports —— 那才是真的失控。
    # 直连管理端口（target 自身就落在 deny_ports 上）仍然按下面的规则要审批。
    if cap_lower not in ("port_scan",):
        touched = target_ports | set(scan_ports)
        blocked_ports = sorted({p for p in touched if p in deny_ports})
        if blocked_ports:
            violations.append({"rule": "targets.deny_ports", "detail": f"端口 {blocked_ports} 属于禁用端口"})

    # 3) 时间窗
    ok_window, window_reason = _in_window(policy.get("window") or {}, now)
    if not ok_window:
        violations.append({"rule": "window", "detail": window_reason})

    # 4) 有违规但可走审批（先于速率限制消费配额，避免被拒请求白白消耗速率预算）
    if violations:
        return {
            "allowed": False, "need_approval": True, "risk": risk, "rate_limited": False,
            "reason": "策略违规：" + "；".join(v["detail"] for v in violations),
            "violations": violations,
        }

    # 5) 速率（只对主动/破坏性动作计数）
    if risk in ("active", "destructive"):
        limit = int((policy.get("rate") or {}).get("active_per_minute") or 0)
        if not limiter.consume(project.get("id") or "", limit):
            return {
                "allowed": False, "need_approval": False, "risk": risk, "rate_limited": True,
                "reason": "触发速率限制，稍后重试",
                "violations": [{"rule": "rate", "detail": f"超过每分钟 {limit} 次主动动作上限"}],
            }

    return {"allowed": True, "need_approval": False, "risk": risk, "rate_limited": False,
            "reason": "策略校验通过", "violations": []}


def approval_valid_hours() -> int:
    return int((load_policy().get("approval") or {}).get("valid_hours") or 24)


def destructive_always() -> bool:
    return bool((load_policy().get("approval") or {}).get("destructive_always", True))


def snapshot() -> dict:
    """给前端展示用的策略摘要 + 实时配额。"""
    policy = load_policy()
    return {
        "policy": policy,
        "raw": db.get_setting("security.policy", "") or "",
        "runtime": {
            "active_last_minute": {
                pid: limiter.usage(pid)
                for pid in {p["id"] for p in db.q("SELECT id FROM projects WHERE status IN ('Running','Planning')")}
            },
            "limit_per_minute": int((policy.get("rate") or {}).get("active_per_minute") or 0),
            "approval_valid_hours": approval_valid_hours(),
        },
    }
