"""Rabbit Master Core：主 Agent 的统一决策入口。

设计约定（2026-11-05 起彻底贯彻）：**平台不带执行器，也不带大脑**。
- 规划永远由用户指定的主 Agent（用它自己的模型）以 planning 任务完成；
  平台不再内置启发式模板，也不再自己直调任何 LLM；
- 不依赖任何具体 Worker 的内部实现，只通过 Router -> Runtime 接口下派；
- 记忆只提供规划建议，不参与权限判定。
"""
from __future__ import annotations

import threading

from .. import db, memory, quota, registry
from ..events import bus
from . import agent_plan, decomposer, planner, reporter, replanner, reviewer, router

_lock = threading.RLock()


class RabbitMaster:
    def __init__(self) -> None:
        self.name = "Rabbit Master"

    # ---- 状态 ----
    def snapshot(self) -> dict:
        master_agent = registry.get_master()
        return {
            "name": self.name,
            # 规划者就是主 Agent 本身（用它的模型思考）；平台不自带规划模型
            "planner_name": (master_agent or {}).get("name") or "",
            "planner_ready": bool(master_agent),
            "modules": [
                "Planner", "Decomposer", "Router", "Supervisor",
                "Reviewer", "Replanner", "Reporter", "Memory Manager",
            ],
        }

    # ---- 规划 ----
    def plan_project(self, project: dict, reason: str = "initial") -> dict:
        """规划入口：**永远交给主 Agent 拆解与分派**。

        两条路径：
        1. 主 Agent 是拉取型（dsh / Claude 桥）→ 建一条 planning 任务，
           回报前项目停在 Planning（返回 `{"pending": True}`）；
        2. 主 Agent 是 http 型 → 同步调用，拿回计划直接落库。

        「这个目标该从哪些方面打、拆几步、每步给谁」正是主 Agent 存在的意义，
        平台不越俎代庖 —— 没有主 Agent 就没有规划，项目拒绝启动（与
        「平台不带执行器」同一设计约定：池子里有谁，谁来干、谁来想）。
        """
        with _lock:
            goal = project.get("goal", "")
            targets = project.get("targets") or []
            gate = quota.check(project["id"])
            if gate["exhausted"]:
                raise RuntimeError(f"项目 token 预算已耗尽（{gate['spent']}/{gate['budget']}），请调整配额后重试")

            master_agent = registry.get_master()
            if not master_agent:
                raise RuntimeError(
                    "尚未设置主 Agent，无法规划。请先到「Agent 池」将一个终端设为主 Agent"
                    "—— 拆解与分派由它（用它自己的模型）完成，平台不代拆。"
                )
            plan, pending = self._plan_by_master(project, master_agent)
            if pending:
                # 拉取型：计划还没回来，项目保持 Planning。
                # 这里不落任何子任务 —— 拆解结果由主 Agent 决定，平台不自作主张。
                return pending

            if not plan.get("steps"):
                raise RuntimeError("规划失败：未生成任何任务")
            # 安全评估类计划天然依赖目标地址；没有 targets 就一定会在 http_probe 处炸掉，
            # 与其让下游任务连锁 Blocked，不如在规划阶段就说清楚
            if plan.get("intent") == "security" and not targets:
                raise RuntimeError(
                    "这是安全评估类目标，但项目未声明授权目标（targets）。"
                    "请先在项目里补上授权范围再重新规划，避免跑出一批注定失败的任务。"
                )
            return self._commit_plan(project, plan, reason=reason, goal=goal)

    def plan_commit(self, project: dict, plan: dict) -> dict:
        """把主 Agent 异步交回的计划落库。

        供 `engine._settle_plan` 调用：拉取型主 Agent 的规划是异步的，
        回报时已经不在 plan_project 的调用栈里了。
        """
        with _lock:
            return self._commit_plan(
                project, plan, reason="agent-plan", goal=project.get("goal", "")
            )

    def _commit_plan(self, project: dict, plan: dict, reason: str, goal: str) -> dict:
        """校验并落库一份计划。主 Agent 给的与平台自拟的都走这里。"""
        result = decomposer.apply_plan(project, plan, reason=reason)
        if result.get("cycle"):
            bus.publish(
                "plan.cycle",
                "计划存在循环依赖，已阻断执行：" + ", ".join(result["cycle"]),
                project_id=project["id"],
                actor=self.name,
                level="error",
            )
            raise RuntimeError("计划存在循环依赖")
        # 主 Agent 的「任务整体分析 + 各 Agent 能力研判」先单独播一条事件，
        # 用户能先看到它怎么理解这个任务、怎么评价每个执行者，再对照逐条分工。
        analysis = str(plan.get("analysis") or "").strip()
        assessment = plan.get("agent_assessment") or []
        if analysis or assessment:
            lines = []
            if analysis:
                lines.append(f"任务整体分析：{analysis}")
            for row in assessment:
                if isinstance(row, dict) and (row.get("name") or row.get("assessment")):
                    lines.append(
                        f"能力研判 · {row.get('name') or '未命名'}：{row.get('assessment') or ''}"
                    )
            bus.publish(
                "plan.analysis",
                "\n".join(lines)[:4000],
                project_id=project["id"],
                actor=self.name,
                payload={"goal_analysis": plan.get("goal_analysis") or "",
                     "analysis": analysis, "agent_assessment": assessment,
                     "coverage": plan.get("coverage") or []},
            )
        # 每一步的匹配理由与被拒的指派都要让用户看得见，
        # 否则「为什么这步给它」就成了黑箱。平台不再按能力标签匹配，
        # 理由就是主 Agent 自己写的 match_reason。
        for step in plan.get("steps") or []:
            payload = step.get("payload") or {}
            why = payload.get("match_reason") or payload.get("assign_reason")
            if not why:
                continue
            bus.publish(
                "plan.assignment",
                f"分工：「{step.get('title')}」→ {payload.get('assigned_agent_name') or '主 Agent 未分配'}"
                f" —— {why}",
                project_id=project["id"],
                actor=self.name,
                payload={"title": step.get("title"),
                         "assigned": payload.get("assigned_agent_name") or "",
                         "match_reason": why},
            )
        for warning in plan.get("assignment_warnings") or []:
            bus.publish(
                "plan.assign_rejected",
                warning,
                project_id=project["id"],
                actor=self.name,
                level="warn",
            )
        if plan.get("summary"):
            memory.capture(
                project["id"],
                "project",
                f"规划：{plan.get('intent', 'generic')} 类目标",
                f"目标「{goal}」的计划摘要：{plan['summary']}；任务数 {len(plan.get('steps') or [])}。",
                source=f"plan:v{result['version']}",
                conditions={"intent": plan.get("intent"), "mode": plan.get("mode")},
                auto_approve=True,
            )
        # 方案确认：计划落库后先停住，等用户看过「目标解析 / 覆盖表 / 任务数」再放行。
        # 2026-11-13 实测：19 个任务自动开跑，用户发现方向不对取消时已经烧掉 $3。
        # 默认关闭：开启后每次规划都要人工放行，会改变「建项目即开跑」的默认体验，
        # 所以交给设置页显式打开（orchestrator.plan_confirm=true）。
        if str(db.get_setting("orchestrator.plan_confirm", "false") or "").lower() in (
                "1", "true", "yes", "on"):
            steps = len(plan.get("steps") or [])
            db.x("UPDATE projects SET status='Paused', paused_reason=?, updated_at=? WHERE id=?",
                 (f"方案待确认：已拆出 {steps} 个任务，确认后开始执行", db.now(), project["id"]))
            bus.publish(
                "plan.awaiting_confirm",
                f"计划已生成（{steps} 个任务），等待确认后执行",
                project_id=project["id"], actor=self.name, level="warn",
                payload={"steps": steps, "coverage": len(plan.get("coverage") or [])},
            )
        return {**result, "plan": plan}

    def _plan_by_master(self, project: dict, agent: dict) -> tuple[dict | None, dict | None]:
        """由主 Agent 出计划。返回 (计划, pending)，二者必有其一为 None。"""
        roster = agent_plan.describe_roster(registry.list_agents(), agent["id"])
        prompt = agent_plan.build_prompt(project, roster)
        if (agent.get("kind") or "").lower() == "remote":
            task_id = self._queue_plan_task(project, agent, prompt, roster)
            return None, {
                "pending": True,
                "task_id": task_id,
                "agent_id": agent["id"],
                "agent": agent["name"],
                "mode": "agent-queued",
                "summary": f"已请主 Agent「{agent['name']}」拆解目标，等它领取后开始执行",
            }

        if (agent.get("kind") or "").lower() == "native":
            # native（平台本地执行器）已被移除，理论上不会再出现；
            # 出现了就明确拒绝，而不是静默代拆 —— 规划是主 Agent 的职责。
            raise RuntimeError(
                f"主 Agent「{agent['name']}」是本地执行器（native），不具备拆解能力。"
                "请改设一个外部 Agent（如 Claude / dsh 桥）为主 Agent。"
            )

        # http 型：同步调用。它必然有 endpoint，否则平台无处送请求。
        from .. import runtimes

        task = {
            "id": "plan-" + project["id"],
            "title": "拆解目标并分派子任务",
            "description": prompt,
            "capability": "planning",
            "payload": {"plan_prompt": prompt, "roster": [a["name"] for a in roster]},
        }
        try:
            result = runtimes.runtime_for(agent).execute(task, agent, {"upstream": []})
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"主 Agent「{agent['name']}」规划调用失败：{exc}") from exc
        if not result.get("ok"):
            raise RuntimeError(
                f"主 Agent「{agent['name']}」规划失败：{str(result.get('output') or '')[:300]}"
            )
        plan = agent_plan.parse(str(result.get("output") or ""), roster, registry.list_agents())
        if not plan:
            raise RuntimeError(
                f"主 Agent「{agent['name']}」没有按要求返回 JSON 计划"
                f"（回复前 200 字：{str(result.get('output') or '')[:200]}）"
            )
        plan["intent"] = planner._classify(project.get("goal", ""))
        agent_plan.remember_plan(project["id"], plan)
        return plan, None

    def _queue_plan_task(self, project: dict, agent: dict, prompt: str, roster: list[dict],
                         round_no: int = 1) -> str:
        """为拉取型主 Agent 建一条 planning 任务。

        直接预指派给它，不参与路由匹配 —— 规划本来就是它的职责，
        没有「谁更合适」的问题。round_no ≥ 2 时是目标驱动循环的续轮规划：
        meta.round 供 engine._settle_plan 识别（允许空计划=宣布收尾）。
        """
        task_id = db.new_id("tk")
        title = "拆解目标并分派子任务" if round_no <= 1 else f"第 {round_no} 轮：决定续测方向或宣布收尾"
        db.x(
            "INSERT INTO tasks(id, project_id, title, description, objective, capability, "
            "status, agent_id, priority, risk, payload, meta, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                task_id,
                project["id"],
                title,
                prompt,
                f"把项目目标拆成可执行子任务，并指定每步由谁执行：{project.get('goal', '')}",
                "planning",
                "Ready",
                agent["id"],
                100,  # 高优先级：规划不出来，后面什么都不会发生
                "passive",
                db.jdumps({"plan_prompt": prompt, "roster": [a["name"] for a in roster]}),
                db.jdumps({"plan_phase": True, "preassigned": True, "round": round_no}),
                db.now(),
                db.now(),
            ),
        )
        bus.publish(
            "plan.queued",
            f"已把{'' if round_no <= 1 else f'第 {round_no} 轮'}拆解任务交给主 Agent「{agent['name']}」，等待它领取",
            project_id=project["id"],
            task_id=task_id,
            actor=self.name,
            payload={"agent_id": agent["id"], "agent_name": agent["name"], "round": round_no},
        )
        return task_id

    # ---- 目标驱动循环 ----
    def plan_next_round(self, project: dict, decision: dict) -> dict:
        """把覆盖账本交给主 Agent，由它决定续拆还是收尾。

        只支持拉取型主 Agent：续轮规划是异步的，收尾流程不能被同步
        LLM 调用卡住。http 型主 Agent 项目会在事件里说明跳过原因。
        返回 {"queued": bool, ...}。
        """
        with _lock:
            pid = project["id"]
            round_no = int(decision.get("round") or 2)
            gate = quota.check(pid)
            if gate["exhausted"]:
                bus.publish("loop.skipped", f"跳过第 {round_no} 轮：token 预算已耗尽（{gate['spent']}/{gate['budget']}）",
                            project_id=pid, actor=self.name, level="warn")
                return {"queued": False, "reason": "quota"}
            master_agent = registry.get_master()
            if not master_agent:
                bus.publish("loop.skipped", "跳过下一轮：没有可用的主 Agent",
                            project_id=pid, actor=self.name, level="warn")
                return {"queued": False, "reason": "no-master"}
            if (master_agent.get("kind") or "").lower() != "remote":
                bus.publish("loop.skipped",
                            f"跳过下一轮：主 Agent「{master_agent['name']}」是同步型，自动续轮仅支持拉取型桥",
                            project_id=pid, actor=self.name, level="warn")
                return {"queued": False, "reason": "not-remote"}

            roster = agent_plan.describe_roster(registry.list_agents(), master_agent["id"])
            prompt = agent_plan.build_prompt(project, roster, round_note=self._round_note(project, decision))
            task_id = self._queue_plan_task(project, master_agent, prompt, roster, round_no=round_no)
            db.set_setting(f"loop.round:{pid}", str(round_no))
            # 项目回到 Planning：主 Agent 回报后由 _settle_plan 推回 Running 或宣布收尾
            db.x("UPDATE projects SET status='Planning', updated_at=? WHERE id=?", (db.now(), pid))
            bus.publish(
                "loop.round_queued",
                f"目标驱动循环：第 {round_no} 轮已交给主 Agent「{master_agent['name']}」，"
                f"{len(decision.get('untested') or [])} 个资产未覆盖，由它决定续拆还是收尾",
                project_id=pid,
                task_id=task_id,
                actor=self.name,
                payload={"round": round_no, "untested": len(decision.get("untested") or []),
                         "summary": decision.get("summary") or {}},
            )
            return {"queued": True, "task_id": task_id, "round": round_no}

    def _round_note(self, project: dict, decision: dict) -> str:
        """续轮规划附带的上下文：上轮结果 + 覆盖账本 + 收尾出口。"""
        pid = project["id"]
        round_no = int(decision.get("round") or 2)
        summary = decision.get("summary") or {}
        lines = [
            f"## 目标驱动循环 · 第 {round_no} 轮",
            "",
            f"上一轮已结束（第 {decision.get('current_round', 1)} 轮）。资产覆盖账本："
            f"共 {summary.get('total', 0)} 个资产，其中已证实漏洞 {summary.get('vulnerable', 0)}、"
            f"疑似 {summary.get('suspected', 0)}、已测无发现 {summary.get('tested', 0)}、"
            f"**未覆盖 {summary.get('discovered', 0)}**。",
            "",
            "未覆盖资产（这些还没有任何任务真正测过）：",
        ]
        for a in (decision.get("untested") or [])[:20]:
            lines.append(f"  · [{a.get('kind')}] {a.get('value')}")
        lines += [
            "",
            "**上一轮的发现是这一轮的输入**：可以围绕已证实/疑似漏洞设计深挖与复测步骤"
            "（复测确认是否可利用、验证修复状态），也可以针对未覆盖资产补测。",
            "",
            "**你有两个出口，任选其一**：",
            f"1. 续拆：按同样的 JSON 计划格式输出下一轮步骤（key 请加 r{round_no}- 前缀避免与上轮冲突）；",
            '2. 收尾：如果目标已达成、或剩余资产不值得再测，输出 {"summary": "一句话理由", "steps": []}，'
            "项目将据此结束。",
        ]
        # 上一轮发现清单（标题 + 严重度 + 位置），供深挖与复测决策
        try:
            from .. import exploration

            led = exploration.ledger(pid)
            vulns = [a for a in led.get("assets") or [] if a.get("findings")]
            if vulns:
                lines += ["", "上一轮有发现的资产："]
                for a in vulns[:12]:
                    for f in (a.get("findings") or [])[:3]:
                        lines.append(f"  · [{f.get('severity')}/{f.get('confidence')}] {f.get('title')} —— {a.get('value')}")
        except Exception:  # noqa: BLE001 - 账本取不到不影响规划
            pass
        return "\n".join(lines)

    # ---- 调度 ----
    def route(self, task: dict, exclude: list[str] | None = None, announce: bool = True) -> dict | None:
        return router.route(task, exclude=exclude, announce=announce)

    # ---- 审查 ----
    def review(self, task: dict, result: dict) -> dict:
        verdict = reviewer.review(task, result)
        bus.publish(
            "task.reviewed",
            f"审查「{task['title']}」：{verdict['verdict']}（评分 {verdict['score']}）",
            project_id=task.get("project_id"),
            task_id=task.get("id"),
            actor=self.name,
            level="info" if verdict["passed"] else "warn",
            payload=verdict,
        )
        return verdict

    # ---- 重规划 ----
    def replan(self, task: dict, error: str, attempt: int, tried: list[str]) -> dict:
        return replanner.decide(task, error, attempt, tried)

    # ---- 报告 ----
    def report(self, project_id: str, polish: bool = True) -> dict:
        return reporter.generate(project_id, polish=polish)

    # ---- 记忆 ----
    def capture_experience(self, project_id: str, task: dict, result: dict) -> None:
        if not db.setting_bool("memory.auto_capture", True):
            return
        output = str(result.get("output") or "").strip()
        if len(output) < 20:
            return
        # 经验要能「下次照做」，所以既记结论也记方法，并带上目标特征。
        # 只存一段正文的坏处：同一条经验在检索时无法区分「对什么有效」。
        from .. import findings as findings_mod

        found = findings_mod.from_result(result)
        bits: list[str] = []
        if found:
            bits.append("发现：" + "；".join(
                f"[{f['severity']}] {f['title']}" + (f"（{f['location']}）" if f.get("location") else "")
                for f in found[:6]
            ))
        payload = db.jloads(task.get("payload"), {}) or {}
        target = str(payload.get("target") or payload.get("targets") or "").strip()
        if target:
            bits.append(f"目标：{target[:120]}")
        method = "\n".join(
            f"- {step.get('tool') or step.get('name') or step.get('title') or ''}："
            f"{str(step.get('detail') or step.get('text') or '')[:120]}"
            for step in ((result.get("data") or {}).get("steps") or [])[:6]
            if isinstance(step, dict)
        )
        if method.strip("- ：\n"):
            bits.append("过程：\n" + method)
        bits.append("结论：" + output[:500])
        # 记忆投毒防线（2026-12-02 评审）：auto_approve × 宽松审查门会让
        # Agent 的错误/低质产出沉淀为「经验」并注入未来规划 prompt，黑名单
        # 只有几个字符串挡不住。有 findings（证据链支撑的结论）才自动入库；
        # 没证据的经验只记 pending 等人审 —— 宁可学得慢，不可学错。
        has_evidence = bool(found)
        memory.capture(
            project_id,
            "experience",
            f"{task.get('capability')} 有效做法：{task.get('title')}",
            "\n".join(bits)[:1200],
            source=f"task:{task.get('id')}",
            conditions={
                "capability": task.get("capability"),
                "agent": task.get("agent_id"),
                "target": (db.jloads(task.get("payload"), {}) or {}).get("target"),
                "findings": len(found),
            },
            # 任务产出已经过审查门；有证据链的结论才自动入库。
            # 想全部人工把关就关掉 memory.auto_approve_experience。
            auto_approve=has_evidence
            and db.setting_bool("memory.auto_approve_experience", True),
        )

    def capture_agent_trait(self, agent: dict, task: dict, ok: bool) -> None:
        metrics = registry.get_metrics(agent["id"])
        memory.capture(
            None,
            "agent",
            f"{agent['name']} 在 {task.get('capability')} 上的表现",
            f"累计 {metrics.get('total', 0)} 次执行，成功率 {round(float(metrics.get('success_rate') or 0) * 100)}%，"
            f"平均耗时 {metrics.get('avg_latency_ms', 0)}ms。最近一次：{'成功' if ok else '失败'}。",
            source=f"metrics:{agent['id']}",
            conditions={"agent_id": agent["id"], "capability": task.get("capability")},
            auto_approve=True,
        )


master = RabbitMaster()
