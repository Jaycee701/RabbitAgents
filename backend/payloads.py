"""Payload / 绕过经验库：只收录「真的打通过」的攻击载荷。

和 memories.experience 的区别
=============================
`memories` 里那 31 条 experience 是 Agent 的自评叙述（"我擅长 XXX"），
跑完一轮就沉淀成一段文字，下个项目还是从零试 payload。

这里存的是**可执行的最小单元**：
- signature：目标特征（框架 / WAF / 参数位置 / 报错指纹）
- payload：实际发出去的载荷原文
- technique：绕过手法（编码 / 分块 / 大小写 / 注释混淆…）
- condition：命中条件（什么情况下这个 payload 有效）
- evidence：原始 request/response —— 没有它就不能入库

为什么强制证据
==============
渗透里最危险的是「把疑似当已验证」。一个没复现过的 payload 进库，
下次规划时注入提示词，Agent 会当真理照抄，越用越歪。
所以 `record()` 会检查证据，`findings.has_evidence()` 认的字段才算数。

规划注入
========
`for_planning(goal, targets)` 按目标特征匹配（域名/路径/技术栈关键词），
挑出最多 N 条注入主 Agent 提示词 —— 告诉它「这类目标上，上次这么打成了」，
而不是教它怎么攻击（方法论由 playbook 负责）。
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import unquote

from . import db, findings as findings_mod


def display_payload(payload: str) -> str:
    """把 URL 编码的 payload 解码成人能读的形式，省 token 也更好懂。

    库里存原始编码（百分号形式）是为了能原样重放；展示时才解码。
    控制字符（CRLF / NUL）必须转义成 \\r \\n —— 真换行会破坏提示词的行结构，
    还可能让模型把后面的内容当成新指令。
    """
    text = str(payload or "")
    try:
        decoded = unquote(text.replace("+", " "))
    except Exception:  # noqa: BLE001 - 解码失败就用原文
        return text
    if any(c in decoded for c in "\r\n\x00"):
        return (decoded.replace("\r", "\\r").replace("\n", "\\n")
                .replace("\x00", "\\0"))
    return decoded


def _signature_of(item: dict) -> str:
    """从发现里抽目标特征：端点 + 参数 + 技术栈线索，拼成可匹配签名。"""
    endpoint = str(item.get("endpoint") or item.get("url") or item.get("path") or "")
    target = str(item.get("target") or "")
    params = item.get("parameters") or item.get("params") or []
    if isinstance(params, dict):
        params = list(params.keys())
    bits = [x for x in (target, endpoint, *(str(p) for p in params[:5])) if x]
    return " ".join(dict.fromkeys(bits))[:500]


# 载荷提取：只挑「有攻击意味」的参数值，别把 curl 命令整条塞进库。
# 实测 99 条发现里 46 条带查询参数、34 条带 POST body，但没有一条
# 显式写 payload 字段 —— 证据都在 evidence.request 的 curl / 原始报文里。
_SPECIAL = re.compile(r"['\"<>`;|&$\(\)\*\r\n]|\.\./|%[0-9a-fA-F]{2}|\\x[0-9a-fA-F]{2}")
_NOISE_VALUES = {"1", "0", "true", "false", "yes", "no", "on", "off", "submit", "确定", "搜索"}


def _extract_request(evidence: Any) -> str:
    """从 evidence（dict 或 list）里拿到原始请求文本。"""
    if isinstance(evidence, dict):
        return str(evidence.get("request") or evidence.get("raw") or evidence.get("command") or "")
    if isinstance(evidence, list):
        for entry in evidence:
            if isinstance(entry, dict):
                req = str(entry.get("request") or entry.get("raw") or entry.get("command") or "")
                if req:
                    return req
            elif isinstance(entry, str) and entry.strip():
                return entry
    return ""


def extract_payloads(request: str, limit: int = 6) -> list[str]:
    """从一条请求里抽出可疑载荷。

    判据：查询参数 / POST 字段的值里含特殊字符（引号、尖括号、路径穿越、
    URL 编码等），或长度足够长且不是常见占位值。纯 `?id=453` 这种正常值不收。
    返回去重后的候选，按可疑度（特殊字符数量）降序。
    """
    if not request:
        return []
    found: list[tuple[int, str]] = []

    # 1) URL 查询参数 & POST 表单键值
    # 不限制前缀（curl -d '...' 里的引号会让前缀匹配落空），直接扫 key=value，
    # 再用「值里必须有可疑字符」把 curl 的 -o/-w 之类噪音挡掉。
    # 值允许带空格和引号（SQLi 常见 `id=admin' OR 1=1--`），用 & 和换行当边界。
    for match in re.finditer(r"(?<![\w])([A-Za-z_][\w\-]*)=([^\r\n&]+)", request):
        value = match.group(2).strip().strip("'\"")
        # curl 单条命令里 `-d 'a=1' https://x` 会把 URL 吞进值里；遇到协议就截断
        proto = re.search(r"\shttps?://|\s'$", value)
        if proto:
            value = value[: proto.start()].strip().strip("'\"")
        # 原始 HTTP 报文里 `payload HTTP/1.1` 会把协议头吞进载荷
        value = re.sub(r"\s+HTTP/\d(?:\.\d)?\s*$", "", value).strip()
        # URL 编码解出来只是「确定 / 送出 / 登录」这种按钮文字 → 不是 payload。
        # 但也别把真载荷（%3Cscript%3E、%0D%0A、%27）过滤掉：解码后含特殊字符的留。
        if re.fullmatch(r"(?:%[0-9a-fA-F]{2}|[\w\s+])+", value):
            decoded = unquote(value.replace("+", " "))
            if len(decoded) <= 24 and not _SPECIAL.search(decoded):
                continue
        if not value or value in _NOISE_VALUES or len(value) > 600:
            continue
        score = len(_SPECIAL.findall(value)) * 10 + min(len(value), 60) // 10
        if score >= 10:  # 至少含一个特殊字符（URL 编码 / 引号 / 尖括号…）
            found.append((score, value[:600]))

    # 2) 原始 HTTP 报文里的 body 行（key=value 形式，上面可能漏掉）
    for match in re.finditer(r"^[A-Za-z_][\w\-]*=([^\r\n&]+)$", request, re.M):
        value = match.group(1)
        if not value or value in _NOISE_VALUES or len(value) > 600:
            continue
        score = len(_SPECIAL.findall(value)) * 10
        if score >= 10:
            found.append((score, value[:600]))

    # 3) 路径穿越 / 特殊 URI 片段（整段当载荷）
    for match in re.finditer(r"(/[\w.\-]*(?:\.\./){1,}[\w.\-/]*)", request):
        found.append((20, match.group(1)[:600]))

    found.sort(key=lambda x: -x[0])
    seen: set[str] = set()
    out: list[str] = []
    for _, value in found:
        if value not in seen:
            seen.add(value)
            out.append(value)
        if len(out) >= limit:
            break
    return out


def record(project_id: str, task_id: str, items: list[dict]) -> int:
    """从一批**已复现**发现里提取 payload 入库。返回写入条数。

    提取来源（按优先级）：
      1. 发现里显式写的 payload / payloads 字段；
      2. evidence.request 里的 curl / 原始报文，用 extract_payloads 抽可疑参数值。

    仍然强制证据门槛：没有 request/response 的一律不收。
    """
    if not project_id or not task_id or not items:
        return 0
    now = db.now()
    written = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        # 证据口径与 findings 一致：没有 request/response 的一律不收
        if not findings_mod.has_evidence(item):
            continue
        evidence = item.get("evidence") or {}
        request = _extract_request(evidence)

        # 显式 payload 优先；否则从请求里抽
        explicit = item.get("payload") or item.get("payloads") or ""
        if isinstance(explicit, list):
            payloads = [str(x) for x in explicit if str(x).strip()]
        elif explicit:
            payloads = [str(explicit)]
        else:
            payloads = extract_payloads(request)
        if not payloads:
            continue

        signature = _signature_of(item)
        if not signature:
            continue
        technique = str(item.get("technique") or item.get("bypass") or "")
        condition = str(item.get("condition") or item.get("note") or "")
        evidence_blob = evidence if isinstance(evidence, dict) else {"raw": evidence, "request": request}
        for payload in payloads:
            payload = payload.strip()[:4000]
            if not payload:
                continue
            # 幂等：同项目 + 同 payload 只更新命中数与证据，不重复堆条目
            old = db.q1(
                "SELECT id FROM payloads WHERE project_id=? AND payload=? LIMIT 1",
                (project_id, payload),
            )
            if old:
                db.x(
                    "UPDATE payloads SET hits=hits+1, evidence=?, updated_at=? WHERE id=?",
                    (db.jdumps(evidence_blob), now, old["id"]),
                )
            else:
                db.insert(
                    "INSERT INTO payloads(id,signature,category,payload,technique,condition,"
                    "severity,project_id,task_id,evidence,hits,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (db.new_id("pl"), signature,
                     str(item.get("category") or item.get("vuln_type") or "")[:100],
                     payload, technique[:1000], condition[:1000],
                     str(item.get("severity") or "info"), project_id, task_id,
                     db.jdumps(evidence_blob), 1, now, now),
                )
            written += 1
    return written


def for_planning(goal: str = "", targets: Any = None, limit: int = 5) -> list[dict]:
    """按目标特征挑经验，供规划提示词注入。

    匹配口径刻意保守：只认长度 >=4 的公共子串，避免 "a" 这种垃圾命中把
    无关 payload 全捞出来。没匹配上就返回空 —— 宁可不给，也别误导。
    """
    target_text = " ".join(
        [str(goal or "")] + [str(t) for t in (targets or []) if t]
    ).lower()
    if not target_text.strip():
        return []
    rows = db.q("SELECT * FROM payloads ORDER BY hits DESC, updated_at DESC LIMIT 200")
    # 协议/通用词不算特征：否则任何 URL 都有 "https"，所有经验都会命中，
    # 注入一坨无关 payload 反而干扰规划。
    stop = {"https", "http", "www", "com", "net", "org", "test", "api", "login", "localhost"}
    scored: list[tuple[int, dict]] = []
    for r in rows:
        sig = str(r.get("signature") or "").lower()
        if not sig:
            continue
        # 签名按空格/标点拆词，去掉词尾冒号（"https:" 否则绕开 stop 集），
        # 再逐个看是否在目标文本里出现
        raw_words = re.split(r"[\s/:?=&]+", sig)
        words = [w for w in raw_words if len(w) >= 4 and w not in stop]
        hits = sum(1 for w in words if w in target_text)
        if not hits:
            continue
        item = dict(r)
        item["evidence"] = db.jloads(item.get("evidence"), {}) or {}
        scored.append((hits, item))
    scored.sort(key=lambda kv: -kv[0])
    return [x for _, x in scored[:limit]]


def list_all(limit: int = 100, category: str = "") -> list[dict]:
    sql = "SELECT * FROM payloads"
    args: list[Any] = []
    if category:
        sql += " WHERE category=?"
        args.append(category)
    sql += " ORDER BY hits DESC, updated_at DESC LIMIT ?"
    args.append(int(limit))
    out = []
    for r in db.q(sql, tuple(args)):
        item = dict(r)
        item["evidence"] = db.jloads(item.get("evidence"), {}) or {}
        out.append(item)
    return out


def hit(finding_id: str) -> bool:
    """一条 payload 被后续任务再次命中时调用，抬高 hits。"""
    return bool(db.x("UPDATE payloads SET hits=hits+1, updated_at=? WHERE id=?",
                     (db.now(), finding_id)))
