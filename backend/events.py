"""事件总线：进程内发布/订阅 + 落库 + SSE 扇出。

所有状态变化（任务、执行、审批、记忆、Agent）都走这里，Web 控制台通过 SSE 实时接收，
历史事件从 events 表回放。
"""
from __future__ import annotations

import queue
import threading
from typing import Any

from . import db

_MAX_QUEUE = 2000


class EventBus:
    def __init__(self) -> None:
        self._subs: set[queue.Queue] = set()
        self._lock = threading.RLock()

    # ---- 订阅 ----
    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=_MAX_QUEUE)
        with self._lock:
            self._subs.add(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            self._subs.discard(q)

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subs)

    # ---- 发布 ----
    def publish(
        self,
        type: str,
        message: str = "",
        *,
        project_id: str | None = None,
        task_id: str | None = None,
        actor: str = "Rabbit Master",
        level: str = "info",
        payload: dict[str, Any] | None = None,
        idempotency_key: str = "",
        **extra: Any,
    ) -> dict:
        """发一条事件。

        idempotency_key（可选）：同一业务动作重复发布时只落一条。
        典型场景是「Worker 重复上报」「恢复流程重放同一步骤」——
        没有这个键，前端会看到两条一模一样的记录，统计也会重复计数。
        键的语义是**全局唯一**（调用方自己带上足够区分度，如 f"report:{task_id}:{exec_id}"）。
        命中已有键时直接返回那条历史事件，不再广播 —— 重放不该惊动订阅者。
        """
        if idempotency_key:
            try:
                existing = db.q1("SELECT * FROM events WHERE idem=? LIMIT 1", (idempotency_key,))
            except Exception:  # noqa: BLE001 - 老库没这列时退回普通发布
                existing = None
            if existing:
                existing["payload"] = db.jloads(existing.get("payload"), {})
                existing["deduplicated"] = True
                return existing
        body = dict(payload or {})
        body.update(extra)
        try:
            eid = db.insert(
                "INSERT INTO events(ts, type, project_id, task_id, actor, level, message, payload, idem) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (db.now(), type, project_id, task_id, actor, level, message, db.jdumps(body),
                 idempotency_key or None),
            )
        except Exception:  # noqa: BLE001 - 并发下 idem 键「查后插」竞态：唯一索引
            # 抛 IntegrityError。兜底回查已有事件按「重复发布」返回 —— 否则异常
            # 沿 publish 上抛，会把 _settle 里刚成功的执行打成 Failed。
            existing = db.q1("SELECT * FROM events WHERE idem=? LIMIT 1", (idempotency_key,)) \
                if idempotency_key else None
            if existing is None:
                raise
            existing = dict(existing)
            existing["payload"] = db.jloads(existing.get("payload"), {})
            existing["deduplicated"] = True
            return existing
        event = {
            "id": eid,
            "ts": db.now(),
            "type": type,
            "project_id": project_id,
            "task_id": task_id,
            "actor": actor,
            "level": level,
            "message": message,
            "payload": body,
        }
        with self._lock:
            targets = list(self._subs)
        for q in targets:
            try:
                q.put_nowait(event)
            except queue.Full:
                # 慢消费者：丢弃最旧一条，保持实时性优先
                try:
                    q.get_nowait()
                    q.put_nowait(event)
                except (queue.Empty, queue.Full):
                    pass
        return event

    # ---- 查询 ----
    def recent(self, limit: int = 100, project_id: str | None = None, after_id: int = 0) -> list[dict]:
        """取 after_id 之后的事件（升序）。

        注意 limit 上限 500：这里只服务「打开页面看最近若干条」。
        断线重连要补齐缺口请用 replay()，它分页直到追平，不会静默截断。
        """
        limit = max(1, min(int(limit or 100), 500))
        if project_id:
            rows = db.q(
                "SELECT * FROM events WHERE project_id=? AND id>? ORDER BY id DESC LIMIT ?",
                (project_id, int(after_id or 0), limit),
            )
        else:
            rows = db.q("SELECT * FROM events WHERE id>? ORDER BY id DESC LIMIT ?", (int(after_id or 0), limit))
        rows.reverse()
        for row in rows:
            row["payload"] = db.jloads(row.get("payload"))
        return rows

    def replay(self, after_id: int = 0, project_id: str | None = None,
               max_events: int = 5000, page: int = 200) -> tuple[list[dict], bool]:
        """把 after_id 之后的事件**按 id 升序分页全部取回**，直到追平或触顶。

        为什么不能只用 recent(30)：SSE 断线重连时客户端会回传 Last-Event-ID，
        服务端若只补固定条数，断线期间产生的事件就会被**静默丢弃** ——
        前端看到的是一条有空洞的时间线，而它自己不知道缺了什么。
        实测：断线期间产生 50 条、只补 30 条时，最早的 20 条永久丢失。

        ⚠️ 这里**不能复用 recent() 分页**：recent() 是「取最新的 N 条再反转」，
        拿它当游标会直接跳到末尾，中间那段被跳过（实测 60 条只补到 10 条，
        而且是最新的那 10 条）。补齐必须从头往后走。

        @returns (events, truncated)。truncated=True 表示触到 max_events 上限，
                 还有更多没取完 —— 调用方应当提示客户端「历史过长，已跳过」，
                 而不是假装数据完整。
        """
        out: list[dict] = []
        cursor = int(after_id or 0)
        page = max(1, int(page))
        while True:
            if project_id:
                rows = db.q(
                    "SELECT * FROM events WHERE project_id=? AND id>? ORDER BY id ASC LIMIT ?",
                    (project_id, cursor, page),
                )
            else:
                rows = db.q(
                    "SELECT * FROM events WHERE id>? ORDER BY id ASC LIMIT ?", (cursor, page)
                )
            if not rows:
                return out, False
            for row in rows:
                row["payload"] = db.jloads(row.get("payload"))
            out.extend(rows)
            cursor = int(rows[-1].get("id") or cursor)
            if len(out) >= max_events:
                # 触顶：精确裁到 max_events（page 默认 200，比上限大时不裁会
                # 超发 —— 调用方按 truncated 提示「没看全」，条数却对不上账，
                # 2026-12-02 优化）。
                if len(out) > max_events:
                    out = out[:max_events]
                # 再探一次，确认后面确实还有（而不是刚好取完）。游标必须用
                # **保留集的末尾 id**：裁掉的那截已经把 cursor 推过去了，
                # 用页末 id 探测会永远落空、truncated 恒 False。
                last_id = int(out[-1].get("id") or 0)
                if project_id:
                    probe = db.q1(
                        "SELECT id FROM events WHERE project_id=? AND id>? LIMIT 1",
                        (project_id, last_id),
                    )
                else:
                    probe = db.q1(
                        "SELECT id FROM events WHERE id>? LIMIT 1",
                        (last_id,),
                    )
                return out, bool(probe)
            if len(rows) < page:
                return out, False


bus = EventBus()
