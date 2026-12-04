"""运行时适配层：Native 真实工具 + HTTP Agent Adapter + 容器驱动（实验性）。

NativeRuntime 里的每个工具都是真干活的（真实 HTTP 请求、真实 TCP 连接、真实文件扫描），
不是 sleep 占位。HTTP Adapter 对端未启动时抛 AgentOffline，由调度器改派其它 Agent。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from . import db, traffic

UA = "RabbitAgents/0.1 (+authorized-assessment)"

SECURITY_HEADERS = [
    ("strict-transport-security", "HSTS 缺失，可被降级劫持"),
    ("content-security-policy", "CSP 缺失，XSS 缓解能力下降"),
    ("x-frame-options", "X-Frame-Options 缺失，存在点击劫持风险"),
    ("x-content-type-options", "未禁用 MIME 嗅探"),
    ("referrer-policy", "Referrer-Policy 缺失"),
    ("permissions-policy", "Permissions-Policy 缺失"),
]

DEFAULT_PORTS = [21, 22, 23, 25, 53, 80, 110, 135, 139, 143, 443, 445, 1433, 1521, 3306, 3389, 5432, 6379, 8080, 8000, 8443, 8888, 9000, 9200, 27017]

COMMON_PATHS = ["/", "/robots.txt", "/sitemap.xml", "/.git/config", "/admin", "/api", "/health", "/swagger-ui.html", "/.env"]


class AgentOffline(RuntimeError):
    pass


class ToolError(RuntimeError):
    pass


# -------- 基础工具 --------

def _fetch(url: str, timeout: float = 8.0, method: str = "GET",
           body: str = "", headers: dict | None = None) -> dict:
    """发一个 HTTP 请求。

    留痕：请求/响应的原始报文落进 traffic_log。
    留痕靠 **contextvars** 传递当前任务上下文 —— 否则每个工具函数都要多带
    一遍 task/execution_id 参数，改一处漏一处。

    只放行 http/https：urlopen 对 file:// 一视同仁，实测读得出
    C:/Windows/win.ini 全文，再经 traffic_log 回显就是任意文件读取。
    mcp._check_http_url 早有同样防护，这里补齐（纵深防御，入口目前挡得住）。
    """
    from urllib.parse import urlparse
    scheme = urlparse(url).scheme.lower()
    if scheme not in ("http", "https"):
        raise ToolError(f"不支持的 URL 协议：{scheme or '（空）'}（只允许 http/https）")
    req_headers = {"User-Agent": UA, "Accept": "*/*"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers, method=method,
                                 data=body.encode("utf-8") if body else None)
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            body_text = resp.read(65536).decode("utf-8", "replace")
            result = {
                "status": resp.status,
                "headers": dict(resp.headers.items()),
                "body": body_text,
                "latency_ms": int((time.perf_counter() - started) * 1000),
                "url": resp.geturl(),
            }
            _trace(method, url, req_headers, body, result)
            return result
    except urllib.error.HTTPError as exc:
        body_text = ""
        try:
            body_text = exc.read(8192).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        result = {
            "status": exc.code,
            "headers": dict(exc.headers.items()) if exc.headers else {},
            "body": body_text,
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "url": url,
        }
        _trace(method, url, req_headers, body, result)
        return result
    except Exception as exc:  # noqa: BLE001 - 网络异常也要留痕
        _trace(method, url, req_headers, body, {}, error=f"{type(exc).__name__}: {exc}")
        raise


# ---- 流量留痕上下文 ----
# 上下文本体在 traffic 模块（MCP 网关也要按任务归因，而 mcp 不能反向导 runtimes）。
# 这里保留同名函数，调用方（engine）不用改。
def set_trace_context(project_id: str = "", task_id: str = "",
                       execution_id: str = "", tool: str = "") -> None:
    """设置当前线程的留痕上下文（由引擎在执行前调用）。"""
    traffic.set_context(project_id=project_id, task_id=task_id,
                        execution_id=execution_id, tool=tool)


def clear_trace_context() -> None:
    traffic.clear_context()


def _trace(method: str, url: str, req_headers: dict, req_body: str,
           result: dict, error: str = "") -> None:
    """写一条流量记录。失败不影响工具执行。"""
    traffic.record_from_context(
        method=method,
        url=url,
        request_headers=req_headers,
        request_body=req_body,
        status=int(result.get("status") or 0),
        response_headers=result.get("headers") or {},
        response_body=str(result.get("body") or ""),
        latency_ms=int(result.get("latency_ms") or 0),
        error=error,
    )


def _tcp_probe(host: str, port: int, timeout: float = 0.6) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (OSError, socket.timeout):
        return False


def _banner(host: str, port: int, timeout: float = 1.0) -> str:
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            try:
                data = sock.recv(256)
                return data.decode("utf-8", "replace").strip().replace("\r\n", " ")[:120]
            except (socket.timeout, OSError):
                return ""
    except (OSError, socket.timeout):
        return ""


def _norm_url(target: str, path: str = "/") -> str:
    target = (target or "").strip()
    if not target:
        raise ToolError("缺少目标地址")
    if "://" not in target:
        target = "http://" + target
    parsed = urlparse(target)
    base = f"{parsed.scheme}://{parsed.netloc}"
    return base + path


# -------- 工具实现 --------

def tool_http_probe(payload: dict) -> dict:
    url = _norm_url(payload.get("target", ""), payload.get("path", "/"))
    res = _fetch(url)
    title = ""
    match = re.search(r"<title[^>]*>(.*?)</title>", res["body"], re.I | re.S)
    if match:
        title = re.sub(r"\s+", " ", match.group(1)).strip()[:120]
    headers = {k.lower(): v for k, v in res["headers"].items()}
    return {
        "ok": True,
        "output": (
            f"{url} -> HTTP {res['status']}，{res['latency_ms']}ms，"
            f"Server={headers.get('server', '-')}，Title={title or '-'}"
        ),
        "data": {
            "url": res["url"],
            "status": res["status"],
            "latency_ms": res["latency_ms"],
            "server": headers.get("server", ""),
            "powered_by": headers.get("x-powered-by", ""),
            "content_type": headers.get("content-type", ""),
            "title": title,
            "headers": headers,
        },
    }


def tool_header_audit(payload: dict) -> dict:
    url = _norm_url(payload.get("target", ""))
    res = _fetch(url)
    headers = {k.lower(): v for k, v in res["headers"].items()}
    findings = []
    for header, risk in SECURITY_HEADERS:
        if header not in headers:
            findings.append({"header": header, "present": False, "risk": risk})
    leaked = [
        h for h in ("server", "x-powered-by", "x-aspnet-version", "x-generator") if h in headers
    ]
    score = max(0, 100 - len(findings) * 12 - len(leaked) * 5)
    return {
        "ok": True,
        "output": f"缺失 {len(findings)} 项安全响应头，信息泄露头 {len(leaked)} 项，安全评分 {score}/100",
        "data": {"url": url, "missing": findings, "leaked_headers": {h: headers[h] for h in leaked}, "score": score},
        "findings": [
            {"title": f"缺少 {f['header']}", "severity": "low" if f["header"] != "content-security-policy" else "medium",
             "detail": f["risk"]}
            for f in findings
        ],
    }


def tool_port_scan(payload: dict) -> dict:
    target = (payload.get("target") or "").strip()
    if "://" in target:
        parsed = urlparse(target)
        host = parsed.hostname or ""
        default_port = parsed.port
    else:
        host, _, port_str = target.partition(":")
        default_port = int(port_str) if port_str.isdigit() else None
    if not host:
        raise ToolError("无法解析目标主机")
    ports = payload.get("ports") or DEFAULT_PORTS
    if isinstance(ports, str):
        # 支持 "80,443,8000-8100" 这种写法：真实资产测绘经常要扫一段。
        expanded: list[int] = []
        for piece in re.split(r"[,\s]+", ports.strip()):
            if not piece:
                continue
            m = re.fullmatch(r"(\d{1,5})-(\d{1,5})", piece)
            if m:
                low, high = sorted((int(m.group(1)), int(m.group(2))))
                expanded.extend(range(low, high + 1))
            elif piece.isdigit():
                expanded.append(int(piece))
        ports = expanded
    ports = sorted({int(p) for p in ports if 0 < int(p) < 65536})
    # 上限由设置控制（默认 65535 = 全端口）。想限制就在 Settings 里调
    # `runtime.port_scan.max_ports`；代码不再写死 1024。
    try:
        max_ports = int(db.get_setting("runtime.port_scan.max_ports", "65535") or 65535)
    except (TypeError, ValueError):
        max_ports = 65535
    if max_ports > 0:          # 0 = 不限
        ports = ports[:max_ports]
    try:
        workers = int(db.get_setting("runtime.port_scan.workers", "256") or 256)
    except (TypeError, ValueError):
        workers = 256
    workers = max(1, min(workers, 512))
    if default_port and default_port not in ports:
        ports.insert(0, default_port)

    open_ports: list[dict] = []
    with ThreadPoolExecutor(max_workers=min(workers, len(ports) or 1)) as pool:
        results = list(pool.map(lambda p: (p, _tcp_probe(host, p)), ports))
    for port, is_open in results:
        if is_open:
            open_ports.append({"port": port, "banner": _banner(host, port)})
    open_ports.sort(key=lambda item: item["port"])
    listing = ", ".join(f"{p['port']}" for p in open_ports) or "无"
    return {
        "ok": True,
        "output": f"{host} 扫描 {len(ports)} 个端口，开放 {len(open_ports)} 个：{listing}",
        "data": {"host": host, "scanned": len(ports), "open": open_ports},
    }


def tool_path_discover(payload: dict) -> dict:
    target = payload.get("target", "")
    paths = payload.get("paths") or payload.get("path") or COMMON_PATHS
    if isinstance(paths, str):
        paths = [p.strip() for p in re.split(r"[,\n]", paths) if p.strip()]
    try:
        max_paths = int(db.get_setting("runtime.path_discover.max_paths", "20000") or 20000)
    except (TypeError, ValueError):
        max_paths = 20000
    try:
        workers = int(db.get_setting("runtime.path_discover.workers", "16") or 16)
    except (TypeError, ValueError):
        workers = 16
    paths = [str(p) for p in paths]
    if max_paths > 0:          # 0 = 不限
        paths = paths[:max_paths]

    def _one(path: str):
        try:
            res = _fetch(_norm_url(target, path), timeout=6)
        except (urllib.error.URLError, socket.timeout, OSError):
            return None
        if res["status"] < 400:
            return {"path": path, "status": res["status"], "length": len(res["body"])}
        return None

    found = []
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(paths) or 1))) as pool:
        for item in pool.map(_one, paths):
            if item:
                found.append(item)
    risky = [f for f in found if f["path"] in ("/.git/config", "/.env", "/admin")]
    return {
        "ok": True,
        "output": f"探测 {len(paths)} 条路径，命中 {len(found)} 条："
        + ", ".join(f"{f['path']}({f['status']})" for f in found[:20]),
        "data": {"target": target, "scanned": len(paths), "found": found},
        "findings": [
            {"title": f"敏感路径可访问 {f['path']}", "severity": "high", "detail": f"HTTP {f['status']}",
             "location": f["path"], "target": target,
             "evidence": {"request": f"GET {f['path']}", "response": f"HTTP {f['status']}, "
                                                                     f"{f['length']} bytes"}}
            for f in risky
        ],
    }


# ---------------------------------------
# 主动漏洞验证（vuln_probe）
# ---------------------------------------
# 设计原则：**只证明存在性，不做利用**。
# - 每个参数最多发几条最小请求，命中特征才报，避免「猜测式漏洞」；
# - 不删、不写、不上传、不跑时间盲注（那是破坏性/高负载动作，走 exploit + 审批）；
# - 全程限速，可在设置里调；请求总数有硬上限。
SQL_ERROR_SIGNATURES = (
    "you have an error in your sql syntax",
    "warning: mysql_",
    "unclosed quotation mark",
    "quoted string not properly terminated",
    "pg_query()", "sqlite3.operationalerror", "ora-00933", "ora-01756",
    "microsoft ole db provider for sql server",
    "syntax error at or near",
)
TRAVERSAL_SIGNATURES = ("root:x:0:0", "root:!:0:0", "[boot loader]", "[extensions]")
REDIRECT_PARAM_HINTS = ("next", "url", "uri", "redirect", "redirect_uri", "return",
                        "returnurl", "return_url", "to", "r", "target", "callback", "continue")
_COMMON_PARAM_PROBES = ("id", "q", "s", "search", "page", "file", "path", "name")


def _probe_settings() -> tuple[float, int]:
    """(请求间隔秒, 总请求上限)。默认值按「一轮真实验证够用」给，策略层仍可调。"""
    try:
        interval = float(db.get_setting("runtime.vuln_probe.interval", "0.1") or 0.1)
    except (TypeError, ValueError):
        interval = 0.1
    try:
        cap = int(db.get_setting("runtime.vuln_probe.max_requests", "2000") or 2000)
    except (TypeError, ValueError):
        cap = 2000
    # cap <= 0 表示不限请求数；调用侧用 `budget == 0 or (budget == 0 or attempted < budget)` 判定。
    return max(0.0, min(interval, 5.0)), (0 if cap <= 0 else min(cap, 50000))


def _inject_param(url: str, name: str, value: str) -> str:
    parsed = urlparse(url)
    query = parse_qsl(parsed.query, keep_blank_values=True)
    query = [(k, v) for k, v in query if k != name]
    query.append((name, value))
    return urlunparse(parsed._replace(query=urlencode(query)))


def _snippet_around(text: str, needle: str, span: int = 300) -> str:
    """取命中位置前后一段，作为证据片段（不是整页 HTML）。"""
    body = str(text or "")
    idx = body.find(needle)
    if idx < 0:
        return body[:span]
    start = max(0, idx - span // 3)
    return body[start:idx + span]


def tool_vuln_probe(payload: dict) -> dict:
    """对目标做最小化主动验证：SQL 报错、反射型 XSS、路径穿越、开放重定向、CRLF。

    只测**请求里已经存在**的参数（或 payload.params 显式指定的参数），
    命中特征串才产出 finding；每个 finding 附带原始请求与响应片段。
    """
    raw_target = str(payload.get("target") or "").strip()
    if not raw_target:
        raise ToolError("缺少目标地址")
    base = raw_target if "://" in raw_target else "http://" + raw_target
    parsed = urlparse(base)
    param_names = payload.get("params") or payload.get("param")
    if isinstance(param_names, str):
        param_names = [p.strip() for p in param_names.split(",") if p.strip()]
    existing = [k for k, _ in parse_qsl(parsed.query, keep_blank_values=True)]
    names = [str(n) for n in (param_names or existing or _COMMON_PARAM_PROBES)][:50]

    interval, budget = _probe_settings()
    marker = "rabbitpoc" + uuid.uuid4().hex[:6]
    findings: list[dict] = []
    attempted = 0

    def _request(url: str, method: str = "GET", body: str = "", headers: dict | None = None):
        nonlocal attempted
        if (budget > 0 and attempted >= budget):
            return None
        attempted += 1
        if interval:
            time.sleep(interval)
        try:
            return _fetch(url, timeout=8, method=method, body=body, headers=headers)
        except Exception:  # noqa: BLE001 - 单个探针失败不影响其余
            return None

    def _add(title: str, severity: str, location: str, detail: str,
             request: str, response: str, confidence: str = "confirmed") -> None:
        findings.append({
            "title": title,
            "severity": severity,
            "confidence": confidence,
            "target": base,
            "location": location,
            "detail": detail,
            "repro": f"对 {location} 发送：{request[:300]}",
            "evidence": {"request": request[:2000], "response": response[:2000]},
        })

    for name in names:
        if (budget > 0 and attempted >= budget):
            break
        # 1) SQL 报错注入（只发最容易触发报错的几个最小载荷）
        for probe in ("'", '"', "1' AND '1'='2"):
            if (budget > 0 and attempted >= budget):
                break
            url = _inject_param(base, name, probe)
            res = _request(url)
            if not res:
                continue
            body = (res.get("body") or "").lower()
            if any(sig in body for sig in SQL_ERROR_SIGNATURES):
                _add(f"SQL 注入（报错型）：参数 {name}", "high", f"参数 {name}",
                     "服务端把数据库报错回显到响应里，说明参数被直接拼进 SQL。",
                     f"GET {url}", (res.get("body") or "")[:800])
                break

        # 2) 反射型 XSS：注入带引号尖括号的唯一标记，看是否原样回显
        if (budget == 0 or attempted < budget):
            poc = f"<{marker}>"
            url = _inject_param(base, name, poc)
            res = _request(url)
            if res and poc in (res.get("body") or ""):
                _add(f"反射型 XSS：参数 {name}", "high", f"参数 {name}",
                     "注入的 HTML 片段被原样反射回页面且未编码。",
                     f"GET {url}", _snippet_around(res.get("body") or "", poc))

        # 3) 路径穿越（只读 /etc/passwd 特征，不写文件）
        if (budget == 0 or attempted < budget):
            trav = "../../../../../../../../etc/passwd"
            url = _inject_param(base, name, trav)
            res = _request(url)
            body = (res or {}).get("body") or ""
            if any(sig in body for sig in TRAVERSAL_SIGNATURES):
                _add(f"路径穿越：参数 {name}", "high", f"参数 {name}",
                     "可通过参数读取服务器本地文件（/etc/passwd 特征命中）。",
                     f"GET {url}", _snippet_around(body, "root:"))

        # 4) 开放重定向：把参数换成外部域名，看 Location 是否跟随
        if name.lower() in REDIRECT_PARAM_HINTS and (budget == 0 or attempted < budget):
            evil = "https://example.org/rabbit-redirect"
            url = _inject_param(base, name, evil)
            res = _request(url)
            location = ""
            if res:
                location = str((res.get("headers") or {}).get("Location") or "")
            if "example.org" in location:
                _add(f"开放重定向：参数 {name}", "medium", f"参数 {name}",
                     f"Location 跟随到外部域名：{location}",
                     f"GET {url}", f"HTTP {res.get('status')} Location: {location}")

        # 5) CRLF 注入：尝试让响应头里多出一个自定义头
        if (budget == 0 or attempted < budget):
            crlf = f"{marker}%0d%0aX-{marker}:1"
            url = _inject_param(base, name, crlf)
            res = _request(url)
            headers = {k.lower(): v for k, v in ((res or {}).get("headers") or {}).items()}
            if any(k.startswith("x-" + marker.lower()) for k in headers):
                _add(f"CRLF 头注入：参数 {name}", "medium", f"参数 {name}",
                     "参数值中的换行被写进响应头。",
                     f"GET {url}", str(headers)[:800])

    # 去重 + 排序
    from . import findings as findings_mod

    merged = findings_mod.dedupe(findings_mod.normalize(findings))
    merged.sort(key=findings_mod.sort_key)
    by_sev = findings_mod.summarize(merged)
    lines = [f"目标 {base}：验证 {len(names)} 个参数、共发 {attempted} 个最小请求"]
    if merged:
        for item in merged[:10]:
            lines.append(f"- [{item['severity'].upper()}] {item['title']}")
    else:
        lines.append("- 未发现可复现的注入/穿越/重定向问题（阴性结果，不代表不存在，"
                     "建议结合认证后接口与业务逻辑继续测）")
    return {
        "ok": True,
        "output": "\n".join(lines),
        "data": {"target": base, "params": names, "requests": attempted,
                 "findings": merged, "finding_stats": by_sev},
        "findings": merged,
    }


def tool_recon(payload: dict) -> dict:
    target = (payload.get("target") or "").strip()
    if "://" in target:
        host = urlparse(target).hostname or ""
    else:
        host = target.split(":")[0]
    try:
        addresses = sorted({info[4][0] for info in socket.getaddrinfo(host, None)})
    except socket.gaierror:
        addresses = []
    return {
        "ok": True,
        "output": f"目标 {host} 解析地址：{', '.join(addresses) or '解析失败'}",
        "data": {"host": host, "addresses": addresses},
    }


def tool_analysis(payload: dict) -> dict:
    ctx = payload.get("upstream") or []
    # 编排 lead 的第二次派发：上游是「分支回传」，它不是普通汇总，
    # 要按「先核对每条分支、再下结论」的口径组织，而不是把分支原文拼一遍。
    children = [item for item in ctx if item.get("capability") == "orchestrate"]
    lines = []
    for item in ctx:
        title = item.get("title", "上游")
        body = str(item.get("output", "")).strip()
        if item.get("capability") == "orchestrate":
            lines.append(f"- [{title}] 分支回传（需核对）：{body[:600]}")
            continue
        lines.append(f"- [{title}] {body[:400]}")
    body = "\n".join(lines) if lines else "- 无上游结果"
    if children:
        head = (f"汇总 {len(ctx)} 个上游结论（其中 {len(children)} 条为编排分支回传，"
                "已按「先核对交付物、再汇总」处理）：")
    else:
        head = f"汇总 {len(ctx)} 个上游结论："
    return {"ok": True, "output": f"{head}\n{body}",
            "data": {"upstream_count": len(ctx), "branch_returns": len(children)}}


def tool_risk_assess(payload: dict) -> dict:
    ctx = payload.get("upstream") or []
    findings: list[dict] = []
    for item in ctx:
        for f in item.get("findings") or []:
            findings.append(f)
    weight = {"critical": 25, "high": 15, "medium": 8, "low": 3}
    score = min(100, sum(weight.get(f.get("severity", "low"), 3) for f in findings))
    level = "高" if score >= 45 else ("中" if score >= 15 else "低")
    return {
        "ok": True,
        "output": f"汇总 {len(findings)} 个发现项，综合风险 {level}（{score}/100）",
        "data": {"findings": findings, "risk_score": score, "risk_level": level},
        "findings": findings,
    }


def tool_text_summarize(payload: dict) -> dict:
    text = payload.get("text") or payload.get("content") or ""
    upstream = payload.get("upstream") or []
    if not text:
        # 上游标题也要进正文：只摘输出会把「谁交的哪一段」丢掉，
        # 汇总节点于是看不出这段结论属于哪条任务（测试里就是靠标题断言溯源的）。
        chunks = []
        for item in upstream:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            body = str(item.get("output") or "")
            chunks.append((f"{title}：" if title else "") + body)
        text = "\n".join(chunks)
    sentences = [s.strip() for s in re.split(r"(?<=[。！？.!?\n])\s*", text) if len(s.strip()) > 8]
    return {
        "ok": True,
        "output": "；".join(sentences[:8]) or "（内容过短，无法摘要）",
        "data": {"sentences": len(sentences)},
    }


def tool_file_inventory(payload: dict) -> dict:
    path = payload.get("path") or payload.get("target") or "."
    raw = str(path).strip()
    # 拒绝 UNC / 设备路径：`\\attacker\share` 会触发 SMB 连接并尝试 NTLM 认证，
    # 等于把本机凭据外带；`\\.\` 是设备命名空间，也不是"目录盘点"该碰的范围。
    if raw.startswith(("\\\\", "//", "\\\\.\\", "//./")):
        raise ToolError("file_inventory 不支持 UNC / 设备路径")
    base = os.path.abspath(os.path.expanduser(raw))
    if not os.path.isdir(base):
        raise ToolError(f"目录不存在：{base}")
    total, size, samples = 0, 0, []
    for root, _dirs, files in os.walk(base):
        for name in files:
            if total >= 5000:
                break
            total += 1
            full = os.path.join(root, name)
            try:
                size += os.path.getsize(full)
            except OSError:
                pass
            if len(samples) < 8:
                samples.append(os.path.relpath(full, base))
    return {
        "ok": True,
        "output": f"{base} 下 {total} 个文件，共 {round(size / 1024 / 1024, 2)} MB",
        "data": {"path": base, "files": total, "bytes": size, "samples": samples},
    }


def tool_report(payload: dict) -> dict:
    ctx = payload.get("upstream") or []
    title = payload.get("title") or "任务结果汇总"
    lines = [f"## {title}", ""]
    for item in ctx:
        lines.append(f"### {item.get('title', '子任务')}")
        lines.append("")
        lines.append(str(item.get("output", "")).strip() or "（无输出）")
        for f in item.get("findings") or []:
            lines.append(f"- **{f.get('severity','low').upper()}** {f.get('title')}：{f.get('detail','')}")
        lines.append("")
    # 多路并行时把分路冲突摆在汇总里 —— 不然读者看到的是自相矛盾的两段话，
    # 却没人告诉他「这两处打架」。
    conflict_text = str(payload.get("conflicts") or "").strip()
    if conflict_text:
        lines.append(conflict_text)
        lines.append("")
    return {"ok": True, "output": "\n".join(lines),
            "data": {"sections": len(ctx), "has_conflict": bool(conflict_text)}}


def tool_orchestrate(payload: dict) -> dict:
    """编排 lead 的本地实现：把分支回传按"先核对再汇总"的口径组织成结论。

    外部 LLM lead 会自己调 API 派生分支、自己写汇总；本地执行器没有推理能力，
    能做的是把平台已经收集到的分支结果如实整理出来 —— 至少不是一句占位。
    """
    upstream = payload.get("upstream") or []
    branches: list[dict] = []
    for item in upstream:
        if item.get("capability") != "orchestrate":
            continue
        children = (item.get("data") or {}).get("children") or []
        branches.extend([c for c in children if isinstance(c, dict)])
    lines: list[str] = []
    if not branches:
        return {
            "ok": True,
            "output": "编排 lead：当前没有已回传的分支结果。请用 POST /api/tasks/{id}/children "
                      "派生自包含的子任务，或等待分支回传。",
            "data": {"branches": 0, "pending": True},
        }
    done = [b for b in branches if b.get("status") == "Completed"]
    failed = [b for b in branches if b.get("status") != "Completed"]
    lines.append(f"## 分支汇总（{len(done)} 完成 / {len(failed)} 未完成）")
    lines.append("")
    for item in branches:
        status = item.get("status") or "unknown"
        lines.append(f"### {item.get('title') or '分支'} —— {status}")
        if item.get("error"):
            lines.append(f"- 失败原因：{item['error']}")
        body = str(item.get("output") or "").strip()
        lines.append(body[:800] if body else "- （无输出）")
        for finding in item.get("findings") or []:
            if isinstance(finding, dict):
                sev = str(finding.get("severity") or "").upper() or "未评级"
                lines.append(f"- **{sev}** {finding.get('title', '')}：{finding.get('detail', '')}")
        lines.append("")
    if failed:
        lines.append("> 未完成的分支已列明原因；请核对交付物后再决定是否补测，不要直接当成结论。")
    return {
        "ok": True,
        "output": "\n".join(lines),
        "data": {"branches": len(branches), "completed": len(done), "failed": len(failed)},
    }


NATIVE_TOOLS = {
    "http_probe": tool_http_probe,
    "header_audit": tool_header_audit,
    "port_scan": tool_port_scan,
    "path_discover": tool_path_discover,
    "vuln_probe": tool_vuln_probe,
    "recon": tool_recon,
    "analysis": tool_analysis,
    "risk_assess": tool_risk_assess,
    "text_summarize": tool_text_summarize,
    "file_inventory": tool_file_inventory,
    "report_writing": tool_report,
    "report": tool_report,
    "orchestrate": tool_orchestrate,
}

# 工具安全使用准则：
# 准则随工具声明走，派发时由 engine._context 拼进任务上下文，
# 让"限速、只打授权范围、禁止轰炸式参数"这些约束跟着能力本身，
# 而不是指望规划器或 Agent 自觉。
TOOL_GUIDELINES = {
    "http_probe": "只请求授权范围内的目标；默认 GET、超时 8s；不要对同一目标高频重复探测。",
    "header_audit": "只审计授权范围内的目标；结论必须引用实际观察到的响应头，不要臆测。",
    "port_scan": "仅限授权范围内主机；默认扫 25 个常见端口，可按需扫到全端口"
                 "（`runtime.port_scan.max_ports` 控制上限，默认 65535）。"
                 "全端口扫描很慢但不再是违规动作；Windows 本机注意防火墙会拖慢连接判定。",
    "path_discover": "只探测授权范围内的路径；可用自带字典（默认 9 条常见路径，"
                     "`runtime.path_discover.max_paths` 控制上限，默认 20000）；"
                     "命中 401/403 也记下来，是否绕过认证由后续步骤按 ROE 决定。",
    "vuln_probe": "只做**存在性验证**：最小请求、命中特征才报，不写入、不删改、"
                  "不做时间盲注/爆破；请求预算与间隔走设置（默认 2000 次 / 0.1s）。"
                  "高危结论尽量附原始请求与响应片段，没有证据的会被标「待核实」。",
    "recon": "只收集授权范围内目标的 DNS/地址信息；不要顺带扫描相邻网段。",
    "file_inventory": "只盘点任务指定目录；禁止读取文件内容，只统计数量与体积。",
    "analysis": "结论必须引用上游证据；没有证据支撑的判断要标注'待核实'。",
    "risk_assess": "风险评分必须逐条对应上游发现；没有发现的维度不要编造风险。",
    "report_writing": "只汇总上游已核实的内容；每条高危发现都要能追溯到来源任务。",
    "agent_task": "遵守任务上下文中的 ROE（交战规则）：只在授权范围内行动，"
                  "破坏性操作先申请审批，遇异常立即停止并如实报告。",
    "orchestrate": "你是 lead：用平台编排 API 创建子任务（prompt 必须自包含），"
                   "等待分支回传后先核对交付物再汇总；不要自动重试失败的分支。",
    "container_exec": "镜像与命令由 payload 显式给出；命令以参数数组传入（不过 shell）；"
                      "默认无网络（--network none）；禁止挂载宿主敏感目录。",
}


class ContainerRuntime:
    """实验性容器驱动：把主动工具放进 Docker 里跑，平台只下发"镜像 + 参数数组"。

    安全边界：
    - 命令必须是参数数组，绝不拼 shell；
    - 默认 `--network none`（payload 可显式要 bridge，需设置允许）；
    - 资源上限（内存/CPU）与总超时由设置控制；
    - 镜像名白名单字符校验，禁止挂载参数（-v/--volume）混进 cmd。
    """

    kind = "container"

    _IMAGE_RE = re.compile(r"^[a-zA-Z0-9._/\-:@]+$")
    _MAX_OUTPUT = 8000

    def execute(self, task: dict, agent: dict, context: dict) -> dict:
        from . import db as _db

        if not _db.setting_bool("runtime.container.enabled", False):
            raise ToolError("容器驱动未启用（settings: runtime.container.enabled）")
        payload = task.get("payload") or {}
        # 先把 payload 校验完再找 docker：非法参数应当在任何外部依赖之前失败
        image = str(payload.get("image") or agent.get("endpoint") or "").strip()
        if not image or not self._IMAGE_RE.match(image):
            raise ToolError(f"非法镜像名：{image!r}")
        cmd = payload.get("cmd") or []
        if isinstance(cmd, str):
            raise ToolError("cmd 必须是参数数组（不允许 shell 字符串）")
        if not isinstance(cmd, list) or not cmd or not all(isinstance(c, str) for c in cmd):
            raise ToolError("cmd 必须是非空字符串数组")
        joined = " ".join(cmd)
        if re.search(r"(^|\s)(-{1,2})(v|volume|mount|privileged|pid|userns)(\b|=)", joined):
            raise ToolError("cmd 中禁止出现挂载/提权参数（-v/--volume/--privileged 等）")
        network = str(payload.get("network") or "none").strip()
        if network not in ("none", "bridge"):
            raise ToolError("network 只允许 none / bridge")
        if network == "bridge" and not _db.setting_bool("runtime.container.allow_network", False):
            raise ToolError("容器联网未放行（settings: runtime.container.allow_network）")
        docker = shutil.which("docker")
        if not docker:
            raise ToolError("本机没有可用的 docker 命令")
        mem = str(_db.get_setting("runtime.container.memory", "512m") or "512m")
        cpus = str(_db.get_setting("runtime.container.cpus", "1") or "1")
        timeout = min(3600, max(5, int(_db.get_setting("runtime.container.timeout", "1800") or 1800)))
        argv = [docker, "run", "--rm", "--network", network, "--memory", mem, "--cpus", cpus, image, *cmd]
        started = time.perf_counter()
        try:
            proc = subprocess.run(  # noqa: S603 - argv 数组直执行，无 shell
                argv, capture_output=True, text=True, timeout=timeout,
                encoding="utf-8", errors="replace",
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "output": f"容器执行超时（>{timeout}s）",
                    "data": {"image": image, "exit_code": -1}}
        output = ((proc.stdout or "") + (proc.stderr or "")).strip()[: self._MAX_OUTPUT]
        return {
            "ok": proc.returncode == 0,
            "output": output or f"（容器退出码 {proc.returncode}，无输出）",
            "data": {"image": image, "exit_code": proc.returncode, "network": network},
            "latency_ms": int((time.perf_counter() - started) * 1000),
        }


class NativeRuntime:
    kind = "native"

    def execute(self, task: dict, agent: dict, context: dict) -> dict:
        payload = dict(task.get("payload") or {})
        payload["upstream"] = context.get("upstream") or []
        capability = task.get("capability") or "generic"
        # 分路冲突提示：汇总节点把它带进正文，读者才知道几路结论哪里打架
        if context.get("conflicts"):
            payload["conflicts"] = context["conflicts"]

        # MCP 外部工具：走网关调用远端，安全判定已在 security/policy 层完成
        if capability.startswith("mcp:"):
            from . import mcp

            started = time.perf_counter()
            # 任务既可显式给 arguments，也可把参数平铺在 payload 里
            arguments = payload.get("arguments")
            if not isinstance(arguments, dict):
                arguments = {k: v for k, v in payload.items()
                             if k not in ("upstream", "target", "conflicts")}
            try:
                result = mcp.call(capability, arguments)
            except mcp.McpError as exc:
                return {"ok": False, "output": str(exc), "data": {"capability": capability}, "latency_ms": 0}
            result["latency_ms"] = int((time.perf_counter() - started) * 1000)
            return result

        handler = NATIVE_TOOLS.get(capability)
        if handler is None:
            # 平台没有这个能力的内置实现 —— **绝不能报「完成」**。
            #
            # 早先这里返回 ok=True + 「由 Native Agent 完成（无专用工具，执行通用流程）」，
            # 而审查网关只对 analysis / report_writing 检查占位输出，于是
            # vuln_probe / exploit / code_review 这类「登记了但没有实现」的能力
            # 会一路绿灯判 Completed。真实渗透里这是最危险的一类假象：
            # 报告写着「已验证」，实际一个 payload 都没发，证据为零。
            #
            # 显式失败让任务走重试/改派，用户能立刻看到「没有对应工具」。
            return {
                "ok": False,
                "output": (
                    f"[{task.get('title') or capability}] 平台内置执行器没有"
                    f"「{capability}」的工具实现，不能算完成。"
                    f"请改派具备该能力的外部 Agent，或先补齐工具实现。"
                ),
                "data": {"capability": capability, "not_implemented": True},
                "latency_ms": 0,
            }
        started = time.perf_counter()
        try:
            result = handler(payload)
        except ToolError as exc:
            # 工具参数不全 / 目标缺失属于「可解释的失败」，不该以异常形式
            # 冲出执行器：状态机需要一条明确的 error 记录，而不是堆栈。
            return {"ok": False, "output": str(exc), "data": {"capability": capability},
                    "latency_ms": int((time.perf_counter() - started) * 1000)}
        except Exception as exc:  # noqa: BLE001 - 网络/DNS 等运行时异常同样落成失败
            return {"ok": False, "output": f"{type(exc).__name__}: {exc}",
                    "data": {"capability": capability},
                    "latency_ms": int((time.perf_counter() - started) * 1000)}
        result["latency_ms"] = int((time.perf_counter() - started) * 1000)
        result.setdefault("data", {})
        result["data"]["tool"] = capability
        return result


class HttpAgentRuntime:
    """对接外部 Agent（WorkBuddy / DSH / 自建），约定 POST {endpoint} 收 {task, context} 回 {ok, output}。"""

    kind = "http"

    def execute(self, task: dict, agent: dict, context: dict) -> dict:
        endpoint = (agent.get("endpoint") or "").strip()
        if not endpoint:
            raise AgentOffline("Agent 未配置 endpoint")
        body = json.dumps(
            {
                "task": {
                    "id": task["id"],
                    "title": task["title"],
                    "description": task.get("description", ""),
                    "capability": task.get("capability"),
                    "payload": task.get("payload") or {},
                },
                "context": context,
                "agent": {"id": agent["id"], "name": agent["name"]},
            },
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            endpoint, data=body, headers={"Content-Type": "application/json", "User-Agent": UA}, method="POST"
        )
        started = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace") or "{}")
        except (urllib.error.URLError, socket.timeout, OSError) as exc:
            raise AgentOffline(f"{agent['name']} 不可达：{type(exc).__name__}") from exc
        except json.JSONDecodeError as exc:
            raise ToolError(f"{agent['name']} 返回非 JSON") from exc
        latency = int((time.perf_counter() - started) * 1000)
        return {
            "ok": bool(data.get("ok", True)),
            "output": str(data.get("output", "")),
            "data": data.get("data") or {},
            "findings": data.get("findings") or [],
            "latency_ms": int(data.get("latency_ms") or latency),
        }


_RUNTIMES: dict[str, Any] = {
    "native": NativeRuntime(),
    "http": HttpAgentRuntime(),
    "container": ContainerRuntime(),
}


def runtime_for(agent: dict):
    """按 Agent 类型挑执行器。

    ⚠️ `kind=remote` 必须拦住：这类 Agent 是「拉取型 Worker」（dsh / WorkBuddy CLI 的桥），
    它们的 endpoint 是 `cli://dsh` 这种身份标记，**不是可 POST 的地址**。
    早期这里对未知 kind 一律回落到 http，于是平台对着 `cli://dsh` 发 POST，
    报 "DeepSeek Harness 不可达：URLError" —— 看着像 Agent 掉线，
    实际是「拉取型根本不该被推送」。
    """
    kind = (agent.get("kind") or "native").lower()
    if kind == "remote":
        raise AgentOffline(
            f"{agent.get('name') or '该 Agent'} 是拉取型 Worker，只能由它主动 claim，不能推送"
        )
    if kind in _RUNTIMES:
        return _RUNTIMES[kind]
    if agent.get("endpoint"):
        return _RUNTIMES["http"]
    return _RUNTIMES["native"]
