"""资产真值库（Asset Graph）：跨项目复用的「测到了什么」。
ARTEX 把「目标是什么」和「测到了什么程度」拆成两张图。资产图是**全局共享**的
真值库：节点为 root_domain / subdomain / ip / service / app / endpoint，
**跨任务复用同一份**，去重 key 由程序计算，Agent 只提交原始信息。

平台原来的问题
----------
资产只活在任务 payload 里，项目结束就没了。同一个目标开第二个项目，
探测工作从零重来一遍 —— 端口要重扫、路径要重探、响应头要重看。
`memories` 表虽然记了经验，但那是**结论**（"这个站是 Element-UI"），
不是**资产**（"这个站有 3 个接口、2 个子域"），没法回答「哪些已经测过」。

本模块的三张表
----------
- ``assets``          全局资产真值库。dedup_key 唯一，程序算去重。
- ``project_assets``  项目 ↔ 资产关联。同一资产可被多个项目引用。
- 血缘用 ``parent_id`` 表达（domain → subdomain → service → endpoint）。

为什么不把 project_id 直接放进 assets
--------------------
因为资产要跨项目复用。放项目外键就得复制行、复制出多份彼此不同步的副本；
放全局表 + 关联表才能做到「同一个资产，多个项目共用一条记录」。

安全边界
----
资产入库**只记事实，不记凭据**。凭据、token、Cookie 一律不进 assets ——
资产表是跨项目共享的，凭据进这里等于泄给所有项目。
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

from . import db

# 资产类型
KIND_ROOT_DOMAIN = "root_domain"
KIND_SUBDOMAIN = "subdomain"
KIND_IP = "ip"
KIND_SERVICE = "service"
KIND_APP = "app"
KIND_ENDPOINT = "endpoint"
KIND_OTHER = "other"

ALL_KINDS = (
    KIND_ROOT_DOMAIN, KIND_SUBDOMAIN, KIND_IP,
    KIND_SERVICE, KIND_APP, KIND_ENDPOINT, KIND_OTHER,
)

# 明显是凭据的键 —— 这些一律不进资产库（资产跨项目共享，泄出去等于泄给所有项目）
_SECRET_KEYS = re.compile(
    r"(pass|secret|token|cookie|session|auth|key|cred|private|jwt|bearer)",
    re.I,
)


def _is_secret(key: str) -> bool:
    return bool(_SECRET_KEYS.search(str(key or "")))


def _host_of(target: str) -> str:
    """从目标里取主机名（去端口、去协议）。"""
    raw = str(target or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "http://" + raw
    try:
        parsed = urlparse(raw)
        return (parsed.hostname or "").lower()
    except ValueError:
        return ""


def _is_ip(host: str) -> bool:
    return bool(re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", host or ""))


# 常见二级后缀：出现时根域名取末三段（www.example.com → example.com，而不是 com.tw）。
# 不追全量 Public Suffix List，覆盖渗透目标里最常见的这批就够，漏的代价只是
# 根域少挂一层，子域本身仍然入库。
_SECOND_LEVEL_SUFFIXES = {"com", "net", "org", "gov", "edu", "ac", "co", "or"}


def _domain_of(host: str) -> str:
    """取根域名。常规域名取末两段；带二级后缀（.com.tw/.com.cn/.co.uk）取末三段。"""
    parts = (host or "").split(".")
    if len(parts) >= 3 and parts[-2].lower() in _SECOND_LEVEL_SUFFIXES:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def _project_host(project_id: str) -> str:
    """项目授权目标里的第一个主机 —— findings 位置不带主机时的归属兜底。

    渗透类 finding 的 location 常写成「POST /user_login.php」「/phpinfo.php:28」，
    只有路径没有主机；不兜底到项目目标，这些 endpoint 一条都进不了资产库，
    「资产 0 条、发现 27 条」就是这么来的。
    """
    if not project_id:
        return ""
    row = db.q1("SELECT targets FROM projects WHERE id=?", (project_id,))
    targets = db.jloads((row or {}).get("targets"), []) if row else []
    if isinstance(targets, str):
        targets = db.jloads(targets, [])
    for t in targets or []:
        h = _host_of(str(t))
        if h:
            return h
    return ""


# findings 位置里的常见噪音：方法前缀、「（id/password）」这类说明、路径尾部的行号标注
_METHOD_PREFIX = re.compile(r"^(?:GET|POST|PUT|DELETE|HEAD|OPTIONS|PATCH)\s+", re.I)
_PAREN_NOTE = re.compile(r"\s*[（(][^)）]*[)）]\s*$")


def _path_of_location(loc: str) -> str:
    """从 finding 的 location 里剥出纯路径；不是「/开头」的返回空。

    兼容三种写法：
    - 「POST /user_login.php（id/password 表单）」 → /user_login.php
    - 「/phpinfo.php:112,735」                     → /phpinfo.php（行号标注剥掉）
    - 「https://host/path」                        → 由 urlparse 处理，不走这里
    """
    s = _PAREN_NOTE.sub("", str(loc or "").strip())
    s = _METHOD_PREFIX.sub("", s).strip()
    if not s.startswith("/"):
        return ""
    s = s.split("?")[0]
    if ":" in s:
        head, tail = s.rsplit(":", 1)
        if re.fullmatch(r"[\d,\s]+", tail):
            s = head
    return s or ""


def _dedup_key(kind: str, value: str) -> str:
    """去重键：同类同值即同一资产。

    程序算，不让 Agent 决定 —— Agent 报「example.com」和「example.com.」
    应当归到同一个根域名下。
    """
    val = str(value or "").strip().lower().rstrip(".")
    if kind in (KIND_ROOT_DOMAIN, KIND_SUBDOMAIN):
        val = val.lstrip(".")
    return f"{kind}:{val}"


def _upsert(kind: str, value: str, parent_id: str = "", meta: dict | None = None) -> str:
    """写入或复用资产，返回资产 id。

    已存在就只补 meta（不覆盖已有信息 —— 先到的事实更完整）。
    """
    value = str(value or "").strip()
    if not value:
        return ""
    key = _dedup_key(kind, value)
    row = db.q1("SELECT id FROM assets WHERE dedup_key=?", (key,))
    if row:
        aid = row["id"]
        if meta:
            old = db.jloads(db.q1("SELECT meta FROM assets WHERE id=?", (aid,))["meta"], {}) or {}
            merged = {**old, **meta}
            db.x("UPDATE assets SET meta=?, updated_at=? WHERE id=?", (db.jdumps(merged), db.now(), aid))
        return aid
    aid = db.new_id("as")
    db.x(
        "INSERT INTO assets(id,kind,value,dedup_key,parent_id,meta,first_seen_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (aid, kind, value, key, parent_id or "", db.jdumps(meta or {}), db.now(), db.now()),
    )
    return aid


def record(project_id: str, kind: str, value: str, parent_id: str = "",
           meta: dict | None = None) -> str:
    """记一个资产并关联到项目。返回资产 id（失败返回空串）。

    meta 里的凭据类字段会被**剔除** —— 资产表跨项目共享。
    """
    if kind not in ALL_KINDS:
        kind = KIND_OTHER
    safe_meta = {k: v for k, v in (meta or {}).items() if not _is_secret(k)}
    aid = _upsert(kind, value, parent_id, safe_meta)
    if not aid:
        return ""
    if project_id:
        db.x(
            "INSERT OR IGNORE INTO project_assets(project_id,asset_id,first_seen_at) VALUES(?,?,?)",
            (project_id, aid, db.now()),
        )
    return aid


def link(project_id: str, asset_id: str) -> None:
    """把已有资产关联到项目（复用时用）。"""
    if project_id and asset_id:
        db.x(
            "INSERT OR IGNORE INTO project_assets(project_id,asset_id,first_seen_at) VALUES(?,?,?)",
            (project_id, asset_id, db.now()),
        )


def list_assets(project_id: str = "", kind: str = "", limit: int = 200) -> list[dict]:
    """列资产。给了 project_id 就只看该项目关联的。"""
    if project_id:
        rows = db.q(
            "SELECT a.* FROM assets a JOIN project_assets pa ON pa.asset_id=a.id "
            "WHERE pa.project_id=? ORDER BY a.kind, a.value LIMIT ?",
            (project_id, max(1, int(limit or 200))),
        )
    else:
        rows = db.q(
            "SELECT * FROM assets WHERE (?='' OR kind=?) ORDER BY kind, value LIMIT ?",
            (kind, kind, max(1, int(limit or 200))),
        )
    out: list[dict] = []
    for row in rows:
        item = dict(row)
        item["meta"] = db.jloads(item.get("meta"), {}) or {}
        out.append(item)
    return out


def get(asset_id: str) -> dict | None:
    row = db.q1("SELECT * FROM assets WHERE id=?", (asset_id,))
    if not row:
        return None
    item = dict(row)
    item["meta"] = db.jloads(item.get("meta"), {}) or {}
    return item


def children(asset_id: str) -> list[dict]:
    return list_assets(limit=500) if not asset_id else [
        {**r, "meta": db.jloads(r.get("meta"), {}) or {}}
        for r in db.q("SELECT * FROM assets WHERE parent_id=? ORDER BY kind, value", (asset_id,))
    ]


# -------- 从工具产出里抽资产 --------

def extract_from_result(project_id: str, capability: str, data: dict) -> list[str]:
    """从工具产出里抽取资产并入库。返回新增/关联的资产 id 列表。

    只处理**侦察类**能力 —— 扫描/探测/解析类工具的产出是「目标长什么样」，
    是资产；分析/汇总类工具的产出是「结论」，不是资产。
    """
    if not project_id or not data:
        return []
    data = data if isinstance(data, dict) else {}
    ids: list[str] = []

    # ---- 目标主机：任何能力只要带 target/url，都记下主机 ----
    target = str(data.get("target") or data.get("host") or data.get("url") or "")
    host = _host_of(target) if target else ""
    if not host:
        raw_host = str(data.get("host") or "")
        if raw_host and "://" not in raw_host:
            host = raw_host.split(":")[0].lower()
    if not host:
        # 外部 Agent 的产出常不带 target 字段（结论都在 findings 里）——
        # 兜底到项目授权目标，否则后面 findings 的 endpoint 全部没有归属主机。
        host = _project_host(project_id)
    if host:
        if _is_ip(host):
            aid = record(project_id, KIND_IP, host)
            if aid:
                ids.append(aid)
        else:
            root = _domain_of(host)
            root_id = record(project_id, KIND_ROOT_DOMAIN, root)
            if root_id:
                ids.append(root_id)
            if host == root:
                host_id = root_id
            else:
                host_id = record(project_id, KIND_SUBDOMAIN, host, root_id)
                if host_id:
                    ids.append(host_id)
            # ---- 服务 / 应用 ----
            # 指纹（server / powered_by）记进 meta，不混进 service 的 value ——
            # value 是「地址:端口」这种可定位的东西，混进指纹会让同一个服务的
            # 不同指纹变成两条资产（nginx 升级一下就多一条）。
            server = str(data.get("server") or "")
            powered = str(data.get("powered_by") or "")
            if server or powered:
                sid = record(project_id, KIND_SERVICE, host, host_id,
                             {"server": server, "powered_by": powered})
                if sid:
                    ids.append(sid)

    # ---- 开放端口 → service ----
    for item in data.get("open") or []:
        if not isinstance(item, dict):
            continue
        port = item.get("port")
        if port is None:
            continue
        sid = record(project_id, KIND_SERVICE, f"{host}:{port}", "",
                     {"port": port, "banner": str(item.get("banner") or "")[:200]})
        if sid:
            ids.append(sid)

    # ---- 命中路径 → endpoint ----
    for item in data.get("found") or []:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "")
        if not path:
            continue
        eid = record(project_id, KIND_ENDPOINT, f"{host}{path}", "",
                     {"status": item.get("status"), "length": item.get("length")})
        if eid:
            ids.append(eid)

    # ---- 解析地址 → ip ----
    for addr in data.get("addresses") or []:
        if not isinstance(addr, str) or not _is_ip(addr):
            continue
        aid = record(project_id, KIND_IP, addr)
        if aid:
            ids.append(aid)

    # ---- 多目标任务：payload.targets 里的每个主机都要进资产库 ----
    for target in data.get("targets") or []:
        host = _host_of(str(target))
        if host and _is_ip(host):
            aid = record(project_id, KIND_IP, host)
            if aid:
                ids.append(aid)

    # ---- findings 里的目标/位置 → endpoint ----
    # 外部 Agent 报漏洞时一定会写「哪个 URL 的哪个参数」，这是最可靠的资产来源。
    # 以前只从原生工具的 data.open/found 抽，外部 Agent 的产出一条都进不来，
    # 资产库于是永远为空 —— 「下一个项目接着上次打」就无从谈起。
    for finding in data.get("findings") or []:
        if not isinstance(finding, dict):
            continue
        loc = str(finding.get("location") or "")
        tgt = str(finding.get("target") or "")
        # 「https://host/path (203.0.113.10:443)」这类带括号标注的 target：
        # 标注不剥掉会混进 URL path，变成一条脏 endpoint。
        tgt = _PAREN_NOTE.sub("", tgt).strip()
        loc = _PAREN_NOTE.sub("", loc).strip()
        url = ""
        for candidate in (tgt, loc):
            if "://" in candidate:
                url = candidate
                break
        fhost = _host_of(url) if url else ""
        if fhost:
            if _is_ip(fhost):
                aid = record(project_id, KIND_IP, fhost)
            else:
                root = _domain_of(fhost)
                root_id = record(project_id, KIND_ROOT_DOMAIN, root)
                if fhost != root:
                    aid = record(project_id, KIND_SUBDOMAIN, fhost, root_id)
                else:
                    aid = root_id
            if aid:
                ids.append(aid)
        base_host = fhost or host
        # 路径来自 URL 的 path，或 location 里直接写的路径（/admin、/user?id=1、
        # 「POST /user_login.php（…）」「/phpinfo.php:112,735」都剥出纯路径）。
        # 两者都挂到目标主机下 —— endpoint 是「哪个接口被测过」的唯一凭证。
        fpath = ""
        if url:
            fpath = urlparse(url).path or ""
        if not fpath:
            fpath = _path_of_location(loc)
        if fpath and base_host:
            eid = record(project_id, KIND_ENDPOINT, f"{base_host}{fpath}", "",
                         {"finding": str(finding.get("title") or "")[:80],
                          "severity": finding.get("severity")})
            if eid:
                ids.append(eid)

    return list(dict.fromkeys(ids))


def backfill_project(project_id: str) -> int:
    """给已完成任务补跑资产抽取（返回关联到的资产条数）。

    修引擎传参 bug 之前完成的项目，output_data 里躺着 findings 却没进资产库。
    这里按同样的口径（output_data，含归一化 findings）重跑一遍抽取 ——
    幂等：assets 表按 dedup_key 去重，重跑不会产生重复行。
    """
    if not project_id:
        return 0
    tasks = db.q(
        "SELECT id, capability, output_data, meta FROM tasks WHERE project_id=? AND status='Completed'",
        (project_id,),
    )
    all_ids: list[str] = []
    for task in tasks:
        try:
            data = db.jloads(task.get("output_data"), {})
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(data, dict) or not data:
            continue
        try:
            ids = extract_from_result(project_id, task.get("capability") or "", data)
        except Exception:  # noqa: BLE001 - 单个任务抽取失败不影响其余
            continue
        if not ids:
            continue
        all_ids.extend(ids)
        # 与 engine._settle 同口径：把资产 id 写回任务 meta，「谁发现的」才有溯源
        meta = db.jloads(task.get("meta"), {}) or {}
        existing = set(meta.get("asset_ids") or [])
        merged = list(existing | set(ids[:20]))
        if merged != existing:
            meta["asset_ids"] = merged
            db.x("UPDATE tasks SET meta=? WHERE id=?", (db.jdumps(meta), task["id"]))
    return len(list(dict.fromkeys(all_ids)))


def sources_by_asset(project_id: str) -> dict[str, list[dict]]:
    """资产 → 「是哪个任务发现的」。

    资产表本身不记来源：它是跨项目共享的真值库，同一资产可能被很多任务、
    很多项目碰到过，塞一个 task_id 进去既不准也会互相覆盖。
    所以反查走 `tasks.meta.asset_ids` —— `_settle` 落定成功时会把本次抽到的
    资产 id 记在那里（最多 20 个）。

    界面上的用途很直接：用户点开「资产 12 个」之后，第一个问题就是
    「这条是谁发现的、能去看看那个任务吗」。没有这一层，资产库只是一堆字符串。
    """
    out: dict[str, list[dict]] = {}
    for row in db.q("SELECT id,title,meta FROM tasks WHERE project_id=?", (project_id,)):
        for aid in (db.jloads(row.get("meta"), {}) or {}).get("asset_ids") or []:
            out.setdefault(str(aid), []).append({"task_id": row["id"], "title": row["title"]})
    return out


def coverage(project_id: str = "") -> dict:
    """资产覆盖统计：按类型统计数量。

    回答 ARTEX 的「资产测试覆盖度」问题 —— 有哪些资产、各测过多少。
    `project_id` 为空时统计**全局**资产库（`/api/assets` 用），
    否则只统计该项目关联到的资产（`/api/projects/{id}/assets` 用）。

    早先空 project_id 会走 `WHERE pa.project_id=''`，匹配不到任何行，
    于是全局视图永远显示 0 —— 实际库里是有资产的。
    """
    if project_id:
        rows = db.q(
            "SELECT a.kind, COUNT(*) AS n FROM assets a "
            "JOIN project_assets pa ON pa.asset_id=a.id WHERE pa.project_id=? GROUP BY a.kind",
            (project_id,),
        )
    else:
        rows = db.q("SELECT kind, COUNT(*) AS n FROM assets GROUP BY kind")
    by_kind = {r["kind"]: r["n"] for r in rows}
    total = sum(by_kind.values())
    return {
        "total": total,
        "by_kind": by_kind,
        "kinds": [k for k in ALL_KINDS if k in by_kind],
    }


def known_hosts(project_id: str) -> list[str]:
    """项目里已知的全部主机名 —— 规划时可据此避免重复探测。"""
    rows = db.q(
        "SELECT DISTINCT a.value FROM assets a JOIN project_assets pa ON pa.asset_id=a.id "
        "WHERE pa.project_id=? AND a.kind IN (?,?) ORDER BY a.value",
        (project_id, KIND_ROOT_DOMAIN, KIND_SUBDOMAIN),
    )
    return [r["value"] for r in rows]
