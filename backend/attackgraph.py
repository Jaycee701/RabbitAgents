"""攻击流程图：把「目标长什么样」和「测出了什么」拼成一张能实时看懂的图。

和已有两张图的关系（不重复造数据）
----------------------------------
- `assets.py`   资产库：域名/IP/服务/接口的真值，跨项目共享；
- `exploration.py` 覆盖账本：每个资产测到什么程度（vulnerable/suspected/tested/discovered）；
- **本模块**只做渲染前聚合：资产 + 状态 + 发现 → `nodes` / `edges` / `stats`。

为什么必须补边
--------------
`assets.parent_id` 在实际数据里大量为空 —— 历史任务调 `record()` 时没传
parent_id，直接按它画图会得到一堆孤立点（实测两个已完成项目 parent_id 全空）。
所以边分两档：

1. 有 parent_id → 用它，`kind=discovered`（谁发现了谁）；
2. 没有 → 按 URL 主机归属推导，`kind=resolve`（接口/服务归属哪台主机）。

推导出的主机若资产库里本来没有，就造一个 `synthetic` 节点并明确标注。
宁可显示「这是从接口地址推断的」，也不要让节点凭空消失或孤零零飘着 ——
攻击图的价值就在「路径是连的」，孤立点等于没有图。

分层
----
目标(0) → 主机(1) → 服务(2) → 接口(3) → 发现(4)

固定分层而不是力导向：实时刷新时力导向每帧重排，节点会跳；分层 + 层内
按父节点重心排序，新增一个节点只影响它附近，看的人不会跟丢。
"""
from __future__ import annotations

import hashlib
import re
from urllib.parse import urlparse

from . import assets, db, exploration, findings as findings_mod

LAYERS = ("目标", "主机", "服务", "接口", "发现")

_LAYER_OF_KIND = {
    assets.KIND_ROOT_DOMAIN: 0,
    assets.KIND_SUBDOMAIN: 1,
    assets.KIND_IP: 1,
    assets.KIND_OTHER: 1,
    assets.KIND_SERVICE: 2,
    assets.KIND_APP: 3,
    assets.KIND_ENDPOINT: 3,
}
_FINDING_LAYER = 4
_HOST_KINDS = (assets.KIND_ROOT_DOMAIN, assets.KIND_SUBDOMAIN, assets.KIND_IP, assets.KIND_OTHER)

# 层高上限：超过就截断并在 stats 里说清楚，别让浏览器画一万个节点卡死。
MAX_NODES = 600
_LABEL_MAX = 64

# 同一对节点只能有一条边：真实父子关系 > 子域归属 > 主机归属
_EDGE_RANK = {"discovered": 0, "resolves_to": 1, "subdomain_of": 2,
              "resolve": 3, "finding": 4}


def _short(text: str, limit: int = _LABEL_MAX) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _limit_keep_lines(v, limit: int) -> str:
    """限长但保留换行 —— _short() 会把换行压成空格，HTTP 报文就成一行糊了。"""
    s = str(v or "")
    if len(s) <= limit:
        return s
    return s[: limit - 1] + "…"


def _pretty_evidence(v, limit: int = 500) -> str:
    """把证据值转成浮卡可读文本。

    台账里常见两种脏格式：
      1. Python 列表/字典被 str() 存成字符串：`"[{'request': 'GET ...\\n...'}]"`
         —— 直接显示就是 `[{'request': ...}]` + 字面 `\\n`，根本没法读；
      2. JSON 字符串。
    这里安全解析（ast.literal_eval 只认字面量、不执行代码），再按
    「【请求】/【响应】」分块、把 `\\n` 还原成真换行。解析失败才退回原文。
    """
    import ast as _ast
    import json as _json

    data = v
    if isinstance(v, str):
        s = v.strip()
        for parser in (_json.loads, _ast.literal_eval):
            try:
                parsed = parser(s)
                if isinstance(parsed, (list, tuple, dict)):
                    data = parsed
                    break
            except Exception:
                continue

    if isinstance(data, (list, tuple)):
        parts = []
        for item in data[:3]:                 # 最多 3 组请求/响应，够复核了
            if not isinstance(item, dict):
                parts.append(_short(str(item), limit))
                continue
            for label, key in (("请求", "request"), ("响应", "response")):
                val = item.get(key)
                if val:
                    parts.append(f"【{label}】{_limit_keep_lines(val, limit)}")
            for key, val in item.items():
                if key not in ("request", "response") and val:
                    parts.append(f"【{key}】{_limit_keep_lines(val, limit)}")
        text = "\n".join(parts) if parts else _short(str(data), limit)
    elif isinstance(data, dict):
        parts = []
        for label, key in (("请求", "request"), ("响应", "response")):
            val = data.get(key)
            if val:
                parts.append(f"【{label}】{_limit_keep_lines(val, limit)}")
        for key, val in data.items():
            if key not in ("request", "response") and val:
                parts.append(f"【{key}】{_limit_keep_lines(val, limit)}")
        text = "\n".join(parts) if parts else _short(str(data), limit)
    else:
        text = _short(str(data), limit)
    return text.replace("\\n", "\n")          # 兜底：字面 \n 也还原成换行


def _repro_steps(evidence: dict, location: str = "") -> list:
    """从证据报文里抽「可照着做」的复现步骤。

    不新增数据字段 —— 证据里的 HTTP 请求本身就含方法/路径/payload，
    只是堆在原始报文里没人看得懂。这里挑关键行编成 3~4 步：
      1. 目标参数/位置（来自 location）
      2. 请求方法 + 端点
      3. 实际 payload（含 =<>& 或 script/引号等特征的参数行）
      4. 验证结果（jsdom executed / HTTP 200 / 回显特征）
    """
    evidence = evidence or {}
    steps = []
    if location:
        steps.append(f"定位参数：{_limit_keep_lines(location, 100)}")
    # 只用结构化的 request / response —— 绝不从一锅文本里正则猜 payload：
    # 响应里的 first_line=<script>... 会被误认成请求参数，照做就跑偏（实测踩过）。
    req = evidence.get("request")
    if req:
        steps.append("请求：" + _limit_keep_lines(req, 220))
    resp = evidence.get("response")
    if resp:
        lines = [s.strip() for s in str(resp).splitlines() if s.strip()]
        # 先挑有信息量的行（SQL 错误 / jsdom 执行 / 签名 / 回显），
        # 再退回状态行 —— 只取 `HTTP/1.1 200` 会丢掉关键证据
        verify = next((s for s in lines if re.search(
            r"exact error|error in your|jsdom.*execut|signature=|body_first|回显|You have an error", s, re.I)),
            next((s for s in lines if re.search(r"HTTP/1\.[01]|bytes=", s, re.I)),
                 lines[0] if lines else ""))
        if verify:
            steps.append("验证：" + _limit_keep_lines(verify, 140))
    return steps[:4]


def _finding_evidence(f: dict) -> dict:
    """把台账里的证据报文摘成浮卡能直接展示的键值。

    ledger 的 evidence 可能是 dict（request/response/evidence_detail），也可能
    是 JSON 字符串或 Python repr 字符串；统一走 _pretty_evidence 转成可读文本，
    每段限长，避免原始 HTTP 报文把节点数据撑到几 KB。
    """
    ev = f.get("evidence") or {}
    # 台账里 evidence 绝大多数是 list[{request,response}, ...] ——
    # 必须把 request/response 单独提出来，复现步骤只能从这两个字段取；
    # 否则塞进 evidence_detail 一锅文本，正则会把响应内容误认成 payload。
    if isinstance(ev, (list, tuple)):
        first = next((r for r in ev if isinstance(r, dict) and (r.get("request") or r.get("response"))), None)
        if first:
            ev = dict(first)
        else:
            ev = {"evidence_detail": ev}
    elif isinstance(ev, str):
        try:
            import json as _json
            parsed = _json.loads(ev)
            ev = parsed if isinstance(parsed, dict) else {"evidence_detail": ev}
        except Exception:
            ev = {"evidence_detail": ev}
        if isinstance(ev, (list, tuple)):
            ev = {"evidence_detail": ev}
    if not isinstance(ev, dict):
        ev = {"evidence_detail": ev}
    out = {}
    for k in ("request", "response", "evidence_detail"):
        v = ev.get(k)
        if v:
            out[k] = _pretty_evidence(v)
    return out


def _display(value: str) -> str:
    """资产 value 的展示形态。

    抽取时经常把证据一起塞进 value —— `203.0.113.10 (www.example.com)`、
    `www.example.com (203.0.113.10)`。原样画在图上又长又乱，而且同一台机器
    会因为注释写法不同长出好几个节点。展示层只取主机部分，数据层不动
    （value 参与 dedup_key，改了就成另一条资产了）。
    """
    s = str(value or "").strip()
    if " (" in s:
        head = s.split(" (")[0].strip()
        if head:
            return head
    return s


_IP_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")


def _clean_host(host: str) -> str:
    """把「主机 + 括号注释」压成纯主机名。"""
    return _display(host).lower().strip(" ,;")


def _annotated_ip(value: str) -> str:
    """从 value 的括号注释里摸出 IP（`www.x.com (1.2.3.4)` → `1.2.3.4`）。

    这是资产库里现成的解析关系：抽取时把「域名 (解析到的 IP)」写在一起了。
    用它补一条 域名 → IP 的边，图才有「从域名走到机器」这一层。
    """
    s = str(value or "")
    if " (" not in s:
        return ""
    tail = s.split(" (", 1)[1]
    m = _IP_RE.search(tail)
    return m.group(1) if m else ""


def _fid(title: str, target: str) -> str:
    """发现节点 id：按 (标题, 目标) 定，刷新后同一发现仍是同一个 id。

    不用序号 —— 序号会随发现数量变化而漂移，前端记的坐标与选中态就全乱了。
    """
    raw = f"{title}|{target}".encode("utf-8", "replace")
    return "f:" + hashlib.md5(raw).hexdigest()[:10]


def _norm_url(value: str) -> str:
    s = str(value or "").strip().lower()
    if "://" not in s and s:
        s = "http://" + s
    return s.rstrip("/")


def _path_of(value: str) -> str:
    s = str(value or "").strip()
    if not s:
        return ""
    if "://" not in s:
        s = "http://" + s
    try:
        return (urlparse(s).path or "").rstrip("/").lower()
    except ValueError:
        return ""


def build(project_id: str, limit: int = 400) -> dict:
    """拼一张攻击流程图。项目没有任何资产时返回空态，不抛异常。"""
    items = assets.list_assets(project_id=project_id, limit=limit)
    led = exploration.ledger(project_id)
    state_of = {a["id"]: a["status"] for a in led["assets"]}
    tested_by = {a["id"]: a["tested_by"] for a in led["assets"]}

    from .master import reporter  # 延迟导入：reporter 依赖面广，避免模块级环

    project_findings = reporter.collect_findings(project_id)

    nodes: list[dict] = []
    edges: dict[tuple[str, str], dict] = {}
    host_nodes: dict[str, str] = {}
    endpoint_by_url: dict[str, str] = {}
    endpoint_by_path: dict[tuple[str, str], str] = {}
    node_ids: set[str] = set()
    default_host = assets._project_host(project_id)

    def add_node(node: dict) -> str:
        if node["id"] in node_ids:
            return node["id"]
        node_ids.add(node["id"])
        nodes.append(node)
        return node["id"]

    def add_edge(src: str, dst: str, kind: str) -> None:
        if not src or not dst or src == dst:
            return
        key = (src, dst)
        prev = edges.get(key)
        # 同一对节点只留一条边：真实父子关系优先于推断归属
        if prev is None or _EDGE_RANK.get(kind, 9) < _EDGE_RANK.get(prev["kind"], 9):
            edges[key] = {"from": src, "to": dst, "kind": kind}

    def synthetic_host(host: str) -> str:
        """保证主机节点存在：资产库有就用它，没有就造一个带 synthetic 标记的。

        为什么要造：历史项目的 `parent_id` 大面积为空，资产库里可能只有接口
        没有主机。不补这一步，发现节点会全部孤立在第 4 层，图就退化成散点。
        """
        if not host:
            return ""
        got = host_nodes.get(host)
        if got:
            return got
        nid = add_node({
            "id": "h:" + host,
            "type": "asset",
            "kind": assets.KIND_SUBDOMAIN,
            "label": _short(host),
            "value": host,
            "state": "discovered",
            "layer": 1,
            "synthetic": True,
            "tested_by": [],
            "asset_id": "",
        })
        host_nodes[host] = nid
        root = "" if assets._is_ip(host) else assets._domain_of(host)
        if root and root != host and root in host_nodes:
            add_edge(host_nodes[root], nid, "subdomain_of")
        return nid

    def locate(target: str) -> str:
        """一条发现该挂在哪：完整 URL → 同主机同路径 → 主机 → 项目主主机。"""
        if target:
            got = endpoint_by_url.get(_norm_url(target))
            if got:
                return got
            host = _clean_host(assets._host_of(target))
            path = _path_of(target)
            if host and path:
                got = endpoint_by_path.get((host, path))
                if got:
                    return got
            if host:
                return synthetic_host(host)
        return synthetic_host(default_host)

    # ---- 资产节点 ----
    # 同一台机器在资产库里可能有多种写法（带 IP 注释、带域名注释），
    # `_clean_host` 后相同就合并成一个节点，否则图上会出现三个"看起来一样"的主机。
    alias: dict[str, str] = {}
    host_asset_id: dict[str, str] = {}
    resolved_pairs: list[tuple[str, str]] = []
    for a in items[:MAX_NODES]:
        aid = "a:" + a["id"]
        kind = str(a.get("kind") or assets.KIND_OTHER)
        is_host = kind in _HOST_KINDS
        if is_host:
            host = _clean_host(a["value"])
            if host and host in host_asset_id:
                # 重复写法：并入已有节点，parent_id 指向它时改走 alias
                alias[a["id"]] = host_asset_id[host]
                host_nodes.setdefault(host, host_asset_id[host])
                ip = _annotated_ip(a["value"])
                if ip and ip != host:
                    resolved_pairs.append((host_asset_id[host], ip))
                continue
            if host:
                host_nodes.setdefault(host, aid)
                host_asset_id[host] = aid
                ip = _annotated_ip(a["value"])
                if ip and ip != host:
                    resolved_pairs.append((aid, ip))
        if kind == assets.KIND_ENDPOINT:
            endpoint_by_url.setdefault(_norm_url(a["value"]), aid)
            host = _clean_host(assets._host_of(a["value"]))
            path = _path_of(a["value"])
            if host and path:
                endpoint_by_path.setdefault((host, path), aid)
        add_node({
            "id": aid,
            "type": "asset",
            "kind": kind,
            "label": _short(_display(a.get("value"))),
            "value": str(a.get("value") or ""),
            "state": state_of.get(a["id"], "discovered"),
            "layer": _LAYER_OF_KIND.get(kind, 3),
            "synthetic": False,
            "tested_by": (tested_by.get(a["id"]) or [])[:5],
            "asset_id": a["id"],
        })

    # ---- 资产边：真实父子关系 ----
    known_ids = {n["asset_id"] for n in nodes if n["type"] == "asset"}
    for a in items[:MAX_NODES]:
        parent = str(a.get("parent_id") or "")
        real_parent = parent if parent in known_ids else ""
        if not real_parent:
            mapped = alias.get(parent, "")
            real_parent = mapped[2:] if mapped.startswith("a:") else mapped
        self_id = alias.get(a["id"], "a:" + a["id"])
        if real_parent and real_parent in known_ids:
            add_edge("a:" + real_parent, self_id, "discovered")

    # ---- 资产边：按主机归属推导（parent_id 缺失时的兜底）----
    for a in items[:MAX_NODES]:
        kind = str(a.get("kind") or "")
        if kind in _HOST_KINDS:
            continue
        owner = synthetic_host(_clean_host(assets._host_of(a["value"])))
        if owner:
            add_edge(owner, "a:" + a["id"], "resolve")

    # ---- 发现节点 ----
    sev_counts = {name: 0 for name in findings_mod.SEVERITIES}
    for f in project_findings[:MAX_NODES]:
        ev = _finding_evidence(f)   # 证据规范化一次，detail 与复现步骤共用
        title = str(f.get("title") or "(无标题)")
        target = str(f.get("target") or "")
        sev = str(f.get("severity") or "info")
        if sev not in sev_counts:
            sev = "info"
        sev_counts[sev] += 1
        fid = _fid(title, target)
        add_node({
            "id": fid,
            "type": "finding",
            "kind": "finding",
            "label": _short(title),
            "value": target,
            "state": "vulnerable" if str(f.get("confidence") or "") == "confirmed" else "suspected",
            "layer": _FINDING_LAYER,
            "synthetic": False,
            "severity": sev,
            "confidence": str(f.get("confidence") or ""),
            # 发现详情（浮卡里显示）。注意口径：台账里的字段是 detail / endpoint /
            # evidence，不是 location / repro —— 早先按后两者取，结果全为空，
            # 浮卡只剩严重度和标题。这里把真实字段都带上，并按浮卡的展示习惯
            # 映射到 location / cvss / repro，兼容两条路径（台账 + 老任务扫描）。
            "detail": {
                "location": _short(f.get("endpoint") or f.get("location") or f.get("target"), 160),
                "cvss": str(f.get("cvss") or ""),
                "repro": _short(f.get("detail") or f.get("repro") or "", 240),
                "evidence": ev,
                "task": _short(f.get("task"), 120),
                # 从证据报文里抽出的可照做步骤（浮卡里默认展开）
                "reproSteps": _repro_steps(ev, _short(f.get("endpoint") or "", 100)),
            },
        })
        anchor = locate(target)
        if anchor:
            add_edge(anchor, fid, "finding")

    # ---- 资产边：域名 → IP（value 括号注释里现成的解析关系）----
    # 放在最后：这时 synthetic_host 已经把该有的主机节点都补齐了，
    # 即使 IP 只是某条 finding 的 target，也能连上而不是凭空消失。
    for host_id, ip in resolved_pairs:
        ip_id = synthetic_host(ip)
        if ip_id:
            add_edge(host_id, ip_id, "resolves_to")

    edge_list = [e for e in edges.values() if e["from"] in node_ids and e["to"] in node_ids]

    total_assets = len(items)
    covered = sum(1 for a in led["assets"] if a["status"] != "discovered")
    stats = {
        "assets": total_assets,
        "findings": len(project_findings),
        "nodes": len(nodes),
        "edges": len(edge_list),
        "synthetic": sum(1 for n in nodes if n["synthetic"]),
        "by_state": led["summary"],
        "by_severity": sev_counts,
        "coverage": round(covered / total_assets, 3) if total_assets else 0.0,
        "truncated": total_assets > MAX_NODES or len(project_findings) > MAX_NODES,
    }
    return {
        "project_id": project_id,
        "generated_at": db.now(),
        "layers": list(LAYERS),
        "nodes": nodes,
        "edges": edge_list,
        "stats": stats,
        "signature": _signature(nodes, edge_list),
        "empty": _empty_reason(project_id, total_assets, len(project_findings)),
    }


def _signature(nodes: list[dict], edges: list[dict]) -> str:
    """结构指纹：前端据此跳过「什么都没变」的重绘，避免实时刷新把图刷闪。"""
    raw = "|".join(sorted(n["id"] + n.get("state", "") + n.get("severity", "") for n in nodes))
    raw += "#" + str(len(edges))
    return hashlib.md5(raw.encode("utf-8", "replace")).hexdigest()[:12]


def _empty_reason(project_id: str, asset_count: int, finding_count: int) -> dict | None:
    """空态说明。图空了要告诉人「为什么空、下一步做什么」，而不是只显示一片白。"""
    if asset_count and finding_count:
        return None
    done = db.q1(
        "SELECT COUNT(*) AS n FROM tasks WHERE project_id=? AND status='Completed'",
        (project_id,),
    ) or {}
    completed = int(done.get("n") or 0)
    if not asset_count and not finding_count:
        return {
            "reason": "no-data",
            "title": "还没有可画的东西",
            "hint": ("项目跑完第一个侦察/测试任务后，资产与发现会自动进图。"
                     if not completed else
                     "已有完成的任务但资产库为空 —— 可能是历史项目没做抽取，"
                     "点下面的「从历史任务补抽资产」补一次。"),
            "can_backfill": completed > 0,
        }
    if not asset_count:
        return {
            "reason": "findings-only",
            "title": f"只有 {finding_count} 条发现，没有资产",
            "hint": "发现是从文本里解析出来的，资产没入库。补抽一次资产就能连成路径。",
            "can_backfill": True,
        }
    return {
        "reason": "assets-only",
        "title": f"{asset_count} 个资产，尚无发现",
        "hint": "资产已入库但还没测出问题。图会随任务推进自动长出发现节点。",
        "can_backfill": False,
    }
