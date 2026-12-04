"""流量留痕：原始请求/响应的持久化。

ARTEX 的做法
---------
worker 的**所有** Bash / HTTP 执行都过 MITM 录制代理（端口 8788），
CA 验证、全程留痕。配合审批门形成「每一步操作可追溯、可审查」。

平台的对应做法
----------
平台不做 MITM 代理（那需要改网络栈、装 CA、接管 TLS —— 对本机控制台
过重）。改成**在工具层留痕**：`_fetch` 发出请求时把原始报文记下来，
落进一张表，与任务、执行记录关联。

留什么
------
- **请求行**：METHOD / URL / HTTP 版本
- **请求头**：去掉 Cookie / Authorization 等凭据头（留痕不是泄密）
- **响应行**：HTTP 版本 + 状态码 + 状态文本
- **响应头**：全留（Set-Cookie 也要脱敏）
- **响应体**：截断保存（默认 8KB）—— 完整报文留着意义不大，
  但「出错时的那段上下文」必须能取回

为什么脱敏
------
留痕的目的是**事后复核**，不是**保存凭据**。
请求头里的 Authorization、Cookie 里往往带着能直接用的会话 ——
那些进表就等于给数据库塞了一批可用的凭据。脱敏后仍能回答
「当时发了什么请求、目标回了什么」，这才是复核需要的。

表结构
------
``traffic_log``：一次请求一行。project_id / task_id / execution_id 关联，
tool 标明是哪个工具发的，method / url / status 是索引字段。
"""
from __future__ import annotations

import contextvars
import re
from typing import Any

from . import db

# ---- 留痕上下文 ----
# 用 contextvars 而不是普通全局变量：调度器是多线程的，
# 普通全局变量会让 A 任务的请求被记到 B 任务名下。
#
# 放在 traffic 模块而不是 runtimes：MCP 网关（mcp.call）也要按任务归因，
# 而 runtimes 是懒导入 mcp 的 —— 让 mcp 反过来导 runtimes 就会绕成环。
# 上下文是「这笔流量属于谁」的公共概念，归 traffic 更合理。
_TRACE_CTX: "contextvars.ContextVar[dict]" = contextvars.ContextVar("rabbit_trace_ctx", default={})


def set_context(project_id: str = "", task_id: str = "",
                execution_id: str = "", tool: str = "") -> None:
    """设置当前线程的留痕归属。没有 project_id 就不记（宁可少记也别记错）。"""
    _TRACE_CTX.set({
        "project_id": project_id or "",
        "task_id": task_id or "",
        "execution_id": execution_id or "",
        "tool": tool or "",
    })


def clear_context() -> None:
    _TRACE_CTX.set({})


def current_context() -> dict:
    return dict(_TRACE_CTX.get() or {})

# 响应体保存上限（字节）。够看清「发生了什么」，又不会把库撑爆。
_MAX_BODY = 8192
# 请求头保存上限
_MAX_HEADERS = 40

# 脱敏的请求/响应头。值替换成「***」而不是删掉整行 ——
# 保留「这个头存在」这个事实本身就是复核信息（有没有带认证就是差别）。
_SECRET_HEADERS = re.compile(
    r"^(authorization|proxy-authorization|cookie|set-cookie|x-api-key|"
    r"x-auth-token|x-csrf-token|x-xsrf-token)$",
    re.I,
)
_REDACTED = "***"


def _redact_headers(headers: dict) -> dict:
    """脱敏凭据类头的值，但保留头的存在。"""
    out: dict[str, str] = {}
    for k, v in (headers or {}).items():
        key = str(k)
        if _SECRET_HEADERS.match(key.strip()):
            out[key] = _REDACTED
        else:
            text = str(v)
            out[key] = text[:500]
        if len(out) >= _MAX_HEADERS:
            break
    return out


def _clip_body(text: str) -> str:
    raw = text or ""
    if len(raw) <= _MAX_BODY:
        return raw
    return raw[:_MAX_BODY] + f"\n…（已截断，原始长度 {len(raw)} 字节）"


def record(
    project_id: str,
    task_id: str,
    execution_id: str,
    tool: str,
    method: str,
    url: str,
    request_headers: dict | None = None,
    request_body: str = "",
    status: int = 0,
    response_headers: dict | None = None,
    response_body: str = "",
    latency_ms: int = 0,
    error: str = "",
) -> str:
    """记一条流量。返回记录 id（失败返回空串）。

    记录失败**绝不影响**工具执行的结果 —— 留痕是附带产物，
    不能反过来卡住探测。
    """
    try:
        tid = db.new_id("tf")
        db.x(
            "INSERT INTO traffic_log(id,project_id,task_id,execution_id,tool,method,url,"
            "request_headers,request_body,status,response_headers,response_body,"
            "latency_ms,error,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                tid, project_id or "", task_id or "", execution_id or "", tool or "",
                (method or "GET").upper(), str(url or "")[:1000],
                db.jdumps(_redact_headers(request_headers or {})),
                _clip_body(request_body),
                int(status or 0),
                db.jdumps(_redact_headers(response_headers or {})),
                _clip_body(response_body),
                int(latency_ms or 0),
                str(error or "")[:500],
                db.now(),
            ),
        )
        return tid
    except Exception:  # noqa: BLE001 - 留痕失败不影响主流程
        return ""


def record_from_context(
    method: str,
    url: str,
    request_headers: dict | None = None,
    request_body: str = "",
    status: int = 0,
    response_headers: dict | None = None,
    response_body: str = "",
    latency_ms: int = 0,
    error: str = "",
    tool: str = "",
) -> str:
    """按当前上下文记一条流量；上下文里没有 project_id 就直接跳过。

    给「平台侧自己发起的调用」用 —— 工具层 HTTP（runtimes._fetch）
    和 MCP 网关（mcp.call）都走这里，归属规则只写一份，免得两处漂移。
    """
    ctx = current_context()
    if not ctx.get("project_id"):
        return ""
    return record(
        project_id=ctx.get("project_id", ""),
        task_id=ctx.get("task_id", ""),
        execution_id=ctx.get("execution_id", ""),
        tool=tool or ctx.get("tool", ""),
        method=method,
        url=url,
        request_headers=request_headers,
        request_body=request_body,
        status=status,
        response_headers=response_headers,
        response_body=response_body,
        latency_ms=latency_ms,
        error=error,
    )


def list_traffic(
    project_id: str = "",
    task_id: str = "",
    tool: str = "",
    limit: int = 100,
) -> list[dict]:
    """列流量记录（摘要，不含大字段）。"""
    where: list[str] = []
    params: list[Any] = []
    if project_id:
        where.append("project_id=?")
        params.append(project_id)
    if task_id:
        where.append("task_id=?")
        params.append(task_id)
    if tool:
        where.append("tool=?")
        params.append(tool)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    params.append(max(1, int(limit or 100)))
    rows = db.q(
        "SELECT id,project_id,task_id,execution_id,tool,method,url,status,latency_ms,"
        f"error,created_at FROM traffic_log{clause} ORDER BY id DESC LIMIT ?",
        tuple(params),
    )
    return rows


def get_traffic(tid: str) -> dict | None:
    """取完整一条（含请求/响应原文）。"""
    row = db.q1("SELECT * FROM traffic_log WHERE id=?", (tid,))
    if not row:
        return None
    item = dict(row)
    item["request_headers"] = db.jloads(item.get("request_headers"), {}) or {}
    item["response_headers"] = db.jloads(item.get("response_headers"), {}) or {}
    return item


def stats(project_id: str = "") -> dict:
    """流量统计：请求数、状态码分布、工具分布。"""
    if project_id:
        rows = db.q(
            "SELECT status, COUNT(*) AS n FROM traffic_log WHERE project_id=? GROUP BY status",
            (project_id,),
        )
        tools = db.q(
            "SELECT tool, COUNT(*) AS n FROM traffic_log WHERE project_id=? GROUP BY tool",
            (project_id,),
        )
    else:
        rows = db.q("SELECT status, COUNT(*) AS n FROM traffic_log GROUP BY status")
        tools = db.q("SELECT tool, COUNT(*) AS n FROM traffic_log GROUP BY tool")
    return {
        "total": sum(r["n"] for r in rows),
        "by_status": {str(r["status"]): r["n"] for r in rows},
        "by_tool": {r["tool"] or "-": r["n"] for r in tools},
    }

