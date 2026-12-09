"""执行过程检索：让后到的 Agent 能复用先到者的观察，不必重复劳动。
一次深入的探索里，很多有价值的观察（某个报错、某段响应、某个隐藏参数）
出现在某个 worker 的**执行过程**中，却未必被写成正式的结论。
后来者若看不到这些过程，就会把同样的探测重做一遍。

ARTEX 给 worker 三个检索工具：
- ``search_all_worker_traces(q)``  在同任务其他 work 的执行过程里按关键字检索
- ``list_worker_traces``            先看有哪些 work 跑过
- ``get_worker_trace(intent_id, step_ids)``  取某个 work 具体几步的完整内容

本模块提供平台的对应实现。**数据基础已经存在**：
``executions.steps`` 存的就是结构化过程（工具调用序列、模型、耗时），
``executions.output`` 存最终产出。之前缺的只是检索入口。

边界不变
----
检索只在**同一项目**内进行，且自动排除调用方自己的任务 ——
每个 Agent 仍只做自己领到的那条活，检索只是为了「站在彼此肩膀上」，
不是让一个 Agent 越权去改别人的结论。

安全考虑
----
过程里可能含目标响应片段。检索结果**只回传给同项目的执行者**，
不做全局暴露；命中内容按需截断，避免把整个执行记录灌进上下文。
"""
from __future__ import annotations

import re
from typing import Any

from . import db

# 单条命中的最大返回长度（字符）。命中片段要能看清上下文，
# 又不能把整个执行记录塞进下游上下文。
_MAX_SNIPPET = 600
# 一次检索最多返回多少条命中
_MAX_HITS = 20
# 一次检索扫描最多看多少条执行记录（按时间倒序）
_MAX_SCAN = 400

# 检索用的键名（跨 worker 过程里常出现的技术词）
_STOPWORDS = {
    "the", "and", "for", "with", "this", "that", "from", "have", "has",
    "was", "were", "are", "not", "但", "的", "了", "和", "与", "在", "是",
}


def _tokens(text: str) -> list[str]:
    """把查询串拆成检索用的词元。

    中文按 2-gram 切（与 memory._tokens 同一套思路，SQLite 端做不了
    中文分词，Python 端切更准）；英文数字按单词切。
    """
    raw = (text or "").strip().lower()
    if not raw:
        return []
    words = [w for w in re.findall(r"[a-z0-9_]{2,}", raw) if w not in _STOPWORDS]
    cjk = re.findall(r"[\u4e00-\u9fff]", raw)
    # 中文连续片段切 2-gram：「数据库连接」→ 数据库/据库/连接
    cjk_runs = re.findall(r"[\u4e00-\u9fff]{2,}", raw)
    grams: list[str] = []
    for run in cjk_runs:
        for i in range(len(run) - 1):
            grams.append(run[i:i + 2])
    return words + grams


_LS_LINE = re.compile(r"^[d-][rwxstST-]{9}[.+@]?\s")


def _flatten_ranked(obj: Any, primary: list[str], secondary: list[str],
                    in_result: bool = False, depth: int = 0) -> None:
    """按信息价值分两档展平：
    - primary：Agent 自己的话（工具参数、阶段名、结论正文）—— 真正想找的东西
    - secondary：工具原始输出（HTTP 响应、ls 列表、文件内容）—— 噪音多，仅在
      primary 全无命中时兜底。

    以前不分层，搜个文件名就把整段 `ls -l` 当"命中片段"抖出来，四条结果
    一模一样全靠猜 —— 用户的原话是"为什么都是这种形式"。
    """
    if depth > 6:
        return
    if isinstance(obj, str):
        if obj.strip():
            (secondary if in_result else primary).append(obj)
    elif isinstance(obj, (int, float, bool)):
        return
    elif isinstance(obj, dict):
        # t == "result" 的子树是工具输出；其他（tool 的 input、agent 的正文）算语义
        is_res = in_result or str(obj.get("t") or "") == "result"
        for k, v in obj.items():
            if isinstance(k, str) and k.strip():
                primary.append(k)
            _flatten_ranked(v, primary, secondary, is_res, depth + 1)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _flatten_ranked(item, primary, secondary, in_result, depth + 1)


def _step_texts(row: dict) -> tuple[list[str], list[str]]:
    """一条执行的可检索文本，按 (语义, 工具输出) 分档返回。"""
    primary: list[str] = []
    secondary: list[str] = []
    _flatten_ranked(db.jloads(row.get("steps"), None), primary, secondary)
    output = str(row.get("output") or "")
    if output:
        primary.append(output)
    return primary, secondary


def _snippet_at(text: str, idx: int, tok_len: int, ctx_lines: int = 2) -> tuple[str, int]:
    """按**行**截片段，返回 (片段, 质量分)。

    质量分：命中行是 `ls -l` 那种权限行 → 0（噪音）；否则 1（正文）。
    以前按固定字符窗口截，经常从命中点往回退 120 字符正好退到一坨目录列表，
    读起来像搜索坏了。
    """
    line_start = text.rfind("\n", 0, idx) + 1
    line_end = text.find("\n", idx + tok_len)
    if line_end < 0:
        line_end = len(text)
    hit_line = text[line_start:line_end]
    noisy = bool(_LS_LINE.match(hit_line.strip()))

    start = line_start
    for _ in range(ctx_lines):
        prev = text.rfind("\n", 0, max(0, start - 1))
        if prev < 0:
            start = 0
            break
        start = prev + 1
    end = line_end
    for _ in range(ctx_lines):
        nxt = text.find("\n", end + 1)
        if nxt < 0:
            end = len(text)
            break
        end = nxt
    snippet = text[start:end].strip()
    if len(snippet) > _MAX_SNIPPET:
        snippet = snippet[:_MAX_SNIPPET] + "…"
    return snippet, 0 if noisy else 1


def _match(texts: list[str], toks: list[str]) -> tuple[bool, str]:
    """返回 (是否命中, 最佳命中片段)。

    命中判定：查询的**任一**词元出现即算命中（OR 语义）——多词查询下
    AND 太严，搜「SQL 注入 报错」时命中其一就是相关线索。
    同一批文本里取质量最高的片段（正文优先于 ls 输出），不再"第一个撞上就返回"。
    """
    if not toks:
        return False, ""
    best: tuple[int, int, str] | None = None
    for order, text in enumerate(texts):
        low = text.lower()
        for tok in toks:
            idx = low.find(tok)
            if idx < 0:
                continue
            snippet, quality = _snippet_at(text, idx, len(tok))
            # 质量优先；同质量取靠前的文本（越靠前越是 agent 的开场/结论）
            key = (-quality, order)
            if best is None or key < (best[0], best[1]):
                best = (key[0], key[1], snippet)
    if best is None:
        return False, ""
    return True, best[2]


def search(
    project_id: str,
    query: str,
    exclude_task_id: str = "",
    agent_id: str = "",
    limit: int = _MAX_HITS,
    max_scan: int = _MAX_SCAN,
) -> list[dict]:
    """在同项目内检索其他任务的执行过程。

    返回 [{task_id, task_title, capability, agent_id, agent_name, status,
           started_at, snippet, matched}]，按时间倒序（最近的先）。

    ``agent_id`` 以前只是摆在签名里、SQL 里根本没用 —— 调用方以为能按 Agent
    过滤，实际拿到的是所有人的记录。现在真过滤。``max_scan`` 让上下文场景
    不必扫满 400 条。
    """
    toks = _tokens(query)
    if not project_id or not toks:
        return []

    sql = ("SELECT e.id, e.task_id, e.agent_id, e.status, e.started_at, e.output, e.steps, "
           "t.title AS task_title, t.capability AS capability, a.name AS agent_name "
           "FROM executions e "
           "JOIN tasks t ON t.id = e.task_id "
           "LEFT JOIN agents a ON a.id = e.agent_id "
           "WHERE e.project_id=? AND e.status IN ('Succeeded','Failed','Interrupted')")
    params: list[Any] = [project_id]
    if exclude_task_id:
        sql += " AND e.task_id != ?"
        params.append(exclude_task_id)
    if agent_id:
        sql += " AND e.agent_id = ?"
        params.append(agent_id)
    sql += " ORDER BY e.started_at DESC LIMIT ?"
    params.append(max(1, int(max_scan or _MAX_SCAN)))

    hits: list[dict] = []
    for row in db.q(sql, tuple(params)):
        # 快路径：最终产出命中就不用解析 steps JSON（那是每条几百 KB 的大字段）。
        output = str(row.get("output") or "")
        matched, snippet = _match([output], toks) if output else (False, "")
        if not matched:
            primary, secondary = _step_texts(row)
            if not primary and not secondary:
                continue
            # 先搜 Agent 的语义内容；全无命中才回退到工具原始输出
            matched, snippet = _match(primary, toks)
            if not matched:
                matched, snippet = _match(secondary, toks)
        if not matched:
            continue
        hits.append({
            "execution_id": row["id"],
            "task_id": row["task_id"],
            "task_title": row["task_title"],
            "capability": row["capability"],
            "agent_id": row["agent_id"],
            "agent_name": row.get("agent_name") or row["agent_id"],
            "status": row["status"],
            "started_at": row["started_at"],
            "snippet": snippet,
        })
        if len(hits) >= max(1, int(limit or _MAX_HITS)):
            break
    return hits


def list_traces(project_id: str, limit: int = 50) -> list[dict]:
    """列出本项目跑过哪些执行（谁跑了什么），不按关键字过滤。

    对应 ARTEX 的 list_worker_traces：先看有哪些 work 跑过，
    再决定要不要取某一条的细节。
    """
    rows = db.q(
        "SELECT e.id, e.task_id, e.agent_id, e.status, e.started_at, e.latency_ms, "
        "t.title AS task_title, t.capability AS capability, a.name AS agent_name "
        "FROM executions e JOIN tasks t ON t.id = e.task_id "
        "LEFT JOIN agents a ON a.id = e.agent_id "
        "WHERE e.project_id=? ORDER BY e.started_at DESC LIMIT ?",
        (project_id, max(1, int(limit or 50))),
    )
    out: list[dict] = []
    for row in rows:
        out.append({
            "execution_id": row["id"],
            "task_id": row["task_id"],
            "task_title": row["task_title"],
            "capability": row["capability"],
            "agent_id": row["agent_id"],
            "agent_name": row.get("agent_name") or row["agent_id"],
            "status": row["status"],
            "started_at": row["started_at"],
            "latency_ms": row["latency_ms"],
        })
    return out


def get_trace(execution_id: str, max_steps: int = 30) -> dict | None:
    """取某次执行的完整过程内容。

    对应 ARTEX 的 get_worker_trace(intent_id, step_ids)。
    """
    row = db.q1(
        "SELECT e.id, e.task_id, e.agent_id, e.status, e.started_at, e.finished_at, "
        "e.latency_ms, e.output, e.error, e.steps, "
        "t.title AS task_title, t.capability AS capability, a.name AS agent_name "
        "FROM executions e JOIN tasks t ON t.id = e.task_id "
        "LEFT JOIN agents a ON a.id = e.agent_id WHERE e.id=?",
        (execution_id,),
    )
    if not row:
        return None
    steps = db.jloads(row.get("steps"), None)
    # jloads(None, None) 返回 {}（见 db.jloads 的默认逻辑），不是 []。
    # 契约上 steps 必须是数组：前端 JSON.stringify({}) 会显示一个空对象 {}，
    # 看着像坏了；归一成 [] 才能正确显示「无步骤记录」。
    if not isinstance(steps, list):
        steps = []
    steps = steps[:max(1, int(max_steps or 30))]
    return {
        "execution_id": row["id"],
        "task_id": row["task_id"],
        "task_title": row["task_title"],
        "capability": row["capability"],
        "agent_id": row["agent_id"],
        "agent_name": row.get("agent_name") or row["agent_id"],
        "status": row["status"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "latency_ms": row["latency_ms"],
        "output": row["output"],
        "error": row["error"],
        "steps": steps,
    }


def for_context(project_id: str, task_id: str, query: str, limit: int = 5) -> list[dict]:
    """给任务上下文用的精简版命中结果。

    只回传「谁在哪条任务上发现了什么」，不带完整过程 ——
    上下文要紧凑，完整过程按需再取。
    """
    hits = search(project_id, query, exclude_task_id=task_id, limit=limit, max_scan=50)
    return [
        {
            "task_title": h["task_title"],
            "agent_name": h["agent_name"],
            "snippet": h["snippet"],
        }
        for h in hits
    ]
