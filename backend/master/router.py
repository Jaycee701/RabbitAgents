"""Router：为任务挑选执行 Agent。先过滤再评分，评分细则见 registry。"""
from __future__ import annotations

from .. import registry
from ..events import bus


def route(task: dict, exclude: list[str] | None = None, announce: bool = True) -> dict | None:
    ranked = registry.candidates(task, exclude=exclude)
    if not ranked:
        return None
    best = ranked[0]
    if not best.get("score"):
        if announce:
            rejected = [f"{r['agent']['name']}:{r.get('rejected','')}" for r in ranked if r.get("rejected")]
            bus.publish(
                "agent.none",
                f"没有可用 Agent 执行「{task['title']}」：" + ("；".join(rejected[:4]) or "注册表为空"),
                project_id=task.get("project_id"),
                task_id=task.get("id"),
                actor="Orchestrator",
                level="warn",
                payload={"rejected": rejected[:6]},
            )
        return None
    if announce:
        rejected = [f"{r['agent']['name']}({r.get('rejected')})" for r in ranked if r.get("rejected")]
        bus.publish(
            "agent.matched",
            f"「{task['title']}」匹配到 {best['agent']['name']}（评分 {best['score']:.2f}）",
            project_id=task.get("project_id"),
            task_id=task.get("id"),
            actor="Rabbit Master",
            payload={
                "agent_id": best["agent"]["id"],
                "agent_name": best["agent"]["name"],
                "score": best["score"],
                "parts": best["parts"],
                "rejected": rejected,
                "alternatives": [
                    {"name": r["agent"]["name"], "score": r["score"]} for r in ranked[1:4] if r.get("score")
                ],
            },
        )
    return best
