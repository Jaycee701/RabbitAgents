"""DAG 工具：拓扑分层、环检测、就绪判定。

任务之间的依赖存在 task_edges 表；本模块只做纯图计算，不碰数据库。
"""
from __future__ import annotations

from collections import defaultdict, deque


def build_edges(rows: list[dict]) -> dict[str, set[str]]:
    """rows: [{task_id, depends_on}] -> {task_id: {dep, ...}}"""
    graph: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        graph[row["task_id"]].add(row["depends_on"])
    return graph


def detect_cycle(ids: list[str], deps: dict[str, set[str]]) -> list[str] | None:
    """Kahn 算法；有环时返回环上剩余节点。"""
    indeg = {i: 0 for i in ids}
    children: dict[str, list[str]] = defaultdict(list)
    for node in ids:
        for dep in deps.get(node, ()):  # dep -> node
            if dep in indeg:
                indeg[node] += 1
                children[dep].append(node)
    queue = deque([i for i, d in indeg.items() if d == 0])
    seen = 0
    while queue:
        cur = queue.popleft()
        seen += 1
        for child in children[cur]:
            indeg[child] -= 1
            if indeg[child] == 0:
                queue.append(child)
    if seen == len(ids):
        return None
    return [i for i, d in indeg.items() if d > 0]


def layers(ids: list[str], deps: dict[str, set[str]]) -> dict[str, int]:
    """最长路径分层，用于前端 DAG 布局。"""
    layer: dict[str, int] = {}
    visiting: set[str] = set()
    id_set = set(ids)  # 预计算：原来每次递归重建集合，环大的图 O(n²)

    def resolve(node: str) -> int:
        if node in layer:
            return layer[node]
        if node in visiting:
            # 环上节点：返回 0 且不入 memo（入 memo 会让环上其它节点
            # 拿到错误的层数）。分层只是布局提示，环图系统性低估可接受。
            return 0
        visiting.add(node)
        parents = [d for d in deps.get(node, ()) if d in layer or d in id_set]
        value = 0 if not parents else 1 + max(resolve(p) for p in parents)
        visiting.discard(node)
        layer[node] = value
        return value

    for node in ids:
        resolve(node)
    return layer


def ready_ids(tasks: list[dict], deps: dict[str, set[str]]) -> list[str]:
    """没有未完成依赖、且状态允许被调度的任务。

    Draft 不算 ready：草稿任务还没进调度队列，混进来会占掉
    runnable[:capacity] 的名额（engine 侧虽会再过滤，但名额已被白吃）。
    """
    by_id = {t["id"]: t for t in tasks}
    ready: list[str] = []
    for task in tasks:
        if task["status"] not in ("Ready", "Blocked"):
            continue
        ok = True
        for dep in deps.get(task["id"], ()):
            parent = by_id.get(dep)
            if parent is None:
                continue
            if parent["status"] != "Completed":
                ok = False
                break
        if ok:
            ready.append(task["id"])
    return ready


def descendants(ids: list[str], deps: dict[str, set[str]], root: str) -> list[str]:
    children: dict[str, list[str]] = defaultdict(list)
    for node in ids:
        for dep in deps.get(node, ()):
            children[dep].append(node)
    out: list[str] = []
    stack = [root]
    while stack:
        cur = stack.pop()
        for child in children[cur]:
            if child not in out:
                out.append(child)
                stack.append(child)
    return out
