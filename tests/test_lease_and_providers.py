"""Agent 接入层升级的回归测试。

覆盖四条线，全部离线：
1. 任务租约（claim lease）：领取即发租约、心跳续约、到期回收、
   有租约时长任务不被 120s 平台超时误杀；
2. 主 Agent 兜底分支：早期残留的 self. 引用一触发就 NameError，回归兜住；
3. codex / gemini provider：argv 构造（沙箱/审批映射、会话续传）与事件流解析；
4. 静默判死：_spawn_collect 的 idle/hard 两级超时与输出收集。
"""
from __future__ import annotations

import json
import sys
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import db, registry, workers  # noqa: E402
from backend.master import supervisor  # noqa: E402
from tools import bridge_agent as ba  # noqa: E402


def _project(status: str = "Running") -> str:
    pid = db.new_id("pj")
    db.insert(
        "INSERT INTO projects(id, name, goal, targets, status, mode, roe, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (pid, "租约测试", "目标", json.dumps(["http://127.0.0.1"]), status, "heuristic", "",
         db.now(), db.now()),
    )
    return pid


def _task(project_id: str, capability: str = "agent_task",
          payload: dict | None = None, status: str = "Ready") -> str:
    tid = db.new_id("tk")
    db.insert(
        "INSERT INTO tasks(id, project_id, title, description, capability, status, priority, risk, "
        "payload, meta, created_at, updated_at, parent_task) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (tid, project_id, "任务", "desc", capability, status, 5, "",
         json.dumps(payload or {}), json.dumps({}), db.now(), db.now(), ""),
    )
    return tid


def _exec(task_id: str, project_id: str, agent_id: str, lease_until: str | None,
          started_at: str | None = None, status: str = "Running") -> str:
    eid = db.new_id("ex")
    db.insert(
        "INSERT INTO executions(id, task_id, project_id, agent_id, attempt, status, started_at, "
        "latency_ms, output, error, meta, worker_id, lease_until) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (eid, task_id, project_id, agent_id, 1, status, started_at or db.now(), 0, "", "",
         db.jdumps({"mode": "pull"}), agent_id, lease_until),
    )
    db.x("UPDATE tasks SET current_execution_id=?, status='Assigned' WHERE id=?", (eid, task_id))
    return eid


def _ago(seconds: float) -> str:
    return (datetime.now().astimezone() - timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


def _future(seconds: float) -> str:
    return (datetime.now().astimezone() + timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


def _past(seconds: float) -> str:
    return (datetime.now().astimezone() - timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


# ---------------- 1. 任务租约 ----------------
class TestClaimLease(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        self.pid = _project()
        self.w = workers.register("租约终端", ["agent_task"], "cli://test", 1, "", accept="read,exec")

    def test_claim_writes_lease(self):
        """领任务即发租约：executions.lease_until 非空、随 job 带回时长。"""
        tid = _task(self.pid)
        job = workers.claim(self.w["id"])
        self.assertIsNotNone(job)
        self.assertEqual(job["lease"]["seconds"],
                         db.setting_int("orchestrator.task_timeout", 120) + workers.LEASE_GRACE)
        row = db.q1("SELECT lease_until FROM executions WHERE id=?", (job["execution_id"],))
        self.assertTrue(row and row["lease_until"], "claim 必须写租约")
        until = datetime.fromisoformat(row["lease_until"])
        self.assertGreater(until, datetime.now(until.tzinfo), "租约必须指向未来")

    def test_heartbeat_renews_lease(self):
        """心跳带 inflight_ids → 本 Worker 名下 Running 执行的租约顺延。"""
        _task(self.pid)
        job = workers.claim(self.w["id"])
        eid = job["execution_id"]
        # 人为把租约拨回到 5s 前
        db.x("UPDATE executions SET lease_until=? WHERE id=?", (_ago(5), eid))
        workers.heartbeat(self.w["id"], inflight_ids=[eid])
        until = datetime.fromisoformat(db.q1("SELECT lease_until FROM executions WHERE id=?", (eid,))["lease_until"])
        self.assertGreater(until, datetime.now(until.tzinfo), "心跳续约后租约必须回到未来")

    def test_heartbeat_cannot_renew_others_lease(self):
        """乱报别人的 execution_id 续不了租，也不能复活已回收的执行。"""
        tid = _task(self.pid)
        job = workers.claim(self.w["id"])
        eid = job["execution_id"]
        other = workers.register("旁观终端", ["agent_task"], "cli://x", 1, "", accept="read")
        db.x("UPDATE executions SET lease_until=? WHERE id=?", (_ago(5), eid))
        workers.heartbeat(other["id"], inflight_ids=[eid])
        until = db.q1("SELECT lease_until FROM executions WHERE id=?", (eid,))["lease_until"]
        self.assertLess(datetime.fromisoformat(until), datetime.now(datetime.now().astimezone().tzinfo),
                        "非归属 Worker 的续约必须被 agent_id 条件挡住")
        # 已回收（非 Running）的执行同样不能复活
        db.x("UPDATE executions SET status='Timeout' WHERE id=?", (eid,))
        workers.heartbeat(self.w["id"], inflight_ids=[eid])
        self.assertEqual(db.q1("SELECT status FROM executions WHERE id=?", (eid,))["status"], "Timeout")

    def test_expired_lease_is_reclaimed(self):
        """租约到期（Worker 失联）→ 执行判 Timeout，任务交回重规划。"""
        tid = _task(self.pid)
        job = workers.claim(self.w["id"])
        db.x("UPDATE executions SET lease_until=? WHERE id=?", (_ago(1), job["execution_id"]))
        stale = supervisor.check_timeouts()
        self.assertIn(tid, [t["id"] for t in stale])
        row = db.q1("SELECT status, error FROM executions WHERE id=?", (job["execution_id"],))
        self.assertEqual(row["status"], "Timeout")
        self.assertIn("租约", row["error"])

    def test_fresh_lease_survives_task_timeout(self):
        """租约有效时，跑了远超 task_timeout 的任务不被 120s 误杀。"""
        tid = _task(self.pid)
        job = workers.claim(self.w["id"])
        # started_at 拨到 10 分钟前：老逻辑必判超时；租约在续就不该判
        db.x("UPDATE executions SET started_at=? WHERE id=?", (_ago(600), job["execution_id"]))
        self.assertEqual(supervisor.check_timeouts(), [])
        self.assertEqual(db.q1("SELECT status FROM executions WHERE id=?", (job["execution_id"],))["status"],
                         "Running")

    def test_no_lease_keeps_old_timeout_behavior(self):
        """没有租约的执行（native/push/老数据）维持按 started_at 超时的老逻辑。"""
        # 默认超时已是 3600s，这里显式调回 120 才能验证「老逻辑」本身
        db.set_setting("orchestrator.task_timeout", "120")
        try:
            tid = _task(self.pid)
            _exec(tid, self.pid, self.w["id"], None, started_at=_ago(600))
            stale = supervisor.check_timeouts()
            self.assertIn(tid, [t["id"] for t in stale])
        finally:
            db.set_setting("orchestrator.task_timeout", "3600")

    def test_claim_returns_prev_session_id(self):
        """同任务前次执行留过 session_id → claim 随 job 带回，供 --resume 续传。"""
        tid = _task(self.pid)
        old = _exec(tid, self.pid, self.w["id"], None, status="Failed")
        db.x("UPDATE executions SET meta=? WHERE id=?",
             (db.jdumps({"mode": "pull", "session_id": "sess-abc"}), old))
        # _exec 把任务置成了 Assigned（模拟执行中）；旧执行已 Failed，
        # 把任务放回 Ready 让它可以被再次领取。
        db.x("UPDATE tasks SET status='Ready', current_execution_id='', updated_at=? WHERE id=?",
             (db.now(), tid))
        job = workers.claim(self.w["id"])
        self.assertIsNotNone(job)
        self.assertEqual(job["prev_session_id"], "sess-abc")


# ---------------- 2. 主 Agent 也能直接干活 ----------------
class TestMasterCanClaimNormalTask(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        self.pid = _project()
        self.w = workers.register("唯一主力", ["agent_task"], "cli://dsh", 1, "", accept="read,write,exec")
        registry.set_master(self.w["id"])

    def test_master_claims_normal_task_without_crash(self):
        """主 Agent 负责拆解分派，也能自己干活：普通任务直接领，无需「兜底」判定。"""
        # 需要 exec 的任务：主 Agent 不再先评估「别人能不能接」，直接按能力领走
        tid = _task(self.pid, "port_scan", payload={"needs": "exec"})
        job = workers.claim(self.w["id"])
        self.assertIsNotNone(job, "主 Agent 必须能领到普通任务")
        self.assertEqual(job["task"]["id"], tid)
        # 平台不再替它让路，因此不该再产生「亲自兜底」的解释性事件
        types = [e["type"] for e in db.q("SELECT type FROM events WHERE type='agent.master_fallback'")]
        self.assertNotIn("agent.master_fallback", types)


# ---------------- 3. codex / gemini provider ----------------
def argv_args(**kw) -> SimpleNamespace:
    base = dict(claude_bin="", claude_model="", claude_tools="Read,Grep,Glob", claude_session="",
                codex_bin="", codex_sandbox="", codex_session="",
                gemini_bin="", gemini_model="", gemini_approval="", gemini_session="",
                accept="", cwd=None)
    base.update(kw)
    return SimpleNamespace(**base)


class TestCodexGeminiArgv(unittest.TestCase):
    def test_codex_sandbox_follows_accept(self):
        """沙箱按 accept 推导：read → read-only；含 write/exec → workspace-write。"""
        argv = ba.provider_argv("codex", "P", argv_args(accept="read"), )
        self.assertIn("exec", argv)
        self.assertIn("--json", argv)
        self.assertIn("--skip-git-repo-check", argv)
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
        argv2 = ba.provider_argv("codex", "P", argv_args(accept="read,write"))
        self.assertEqual(argv2[argv2.index("--sandbox") + 1], "workspace-write")

    def test_codex_no_tools_forces_readonly(self):
        """规划任务：codex 用 read-only 沙箱等价禁写。"""
        argv = ba.provider_argv("codex", "P", argv_args(accept="read,write,exec"), no_tools=True)
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")

    def test_codex_resume_uses_subcommand(self):
        """会话续传：codex exec resume <SID> --json ... "prompt"。"""
        argv = ba.provider_argv("codex", "P", argv_args(codex_session="th_9"), resume_sid="th_auto")
        self.assertIn("resume", argv)
        self.assertEqual(argv[argv.index("resume") + 1], "th_9", "手动指定的会话优先")
        self.assertEqual(argv[-1], "P", "提示词永远在 argv 末尾")
        argv2 = ba.provider_argv("codex", "P", argv_args(), resume_sid="th_auto")
        self.assertEqual(argv2[argv2.index("resume") + 1], "th_auto")

    def test_gemini_approval_follows_accept(self):
        """审批模式按 accept 推导：read→default、write→auto_edit、exec→yolo。"""
        a1 = ba.provider_argv("gemini", "P", argv_args(gemini_bin="G.EXE", accept="read"))
        self.assertEqual(a1[a1.index("--approval-mode") + 1], "default")
        a2 = ba.provider_argv("gemini", "P", argv_args(gemini_bin="G.EXE", accept="read,write"))
        self.assertEqual(a2[a2.index("--approval-mode") + 1], "auto_edit")
        a3 = ba.provider_argv("gemini", "P", argv_args(gemini_bin="G.EXE", accept="read,exec"))
        self.assertEqual(a3[a3.index("--approval-mode") + 1], "yolo")

    def test_gemini_plan_mode_for_planning_tasks(self):
        """规划任务：gemini 用 plan 审批模式（不执行工具）。"""
        argv = ba.provider_argv("gemini", "P", argv_args(gemini_bin="G.EXE", accept="read,exec"),
                                no_tools=True)
        self.assertEqual(argv[argv.index("--approval-mode") + 1], "plan")

    def test_gemini_resume_and_prompt_last(self):
        argv = ba.provider_argv("gemini", "P", argv_args(gemini_bin="G.EXE"), resume_sid="g_7")
        self.assertEqual(argv[argv.index("--resume") + 1], "g_7")
        self.assertEqual(argv[-1], "P")


CODEX_STREAM = "\n".join([
    '{"type":"thread.started","thread_id":"th_1"}',
    '{"type":"item.completed","item":{"type":"agent_message","text":"第一段"}}',
    '{"type":"item.completed","item":{"type":"command_execution","command":"ls","exit_code":0}}',
    '{"type":"item.completed","item":{"type":"file_change","changes":{"a.py":"M"}}}',
    '{"type":"turn.completed","usage":{"output_tokens":42}}',
    '{"type":"item.completed","item":{"type":"agent_message","text":"结论在这"}}',
])

GEMINI_STREAM = "\n".join([
    '{"type":"init","sessionId":"g_1","model":"gemini-3"}',
    '{"type":"tool_use","name":"read","args":{"path":"a"}}',
    '{"type":"tool_result","output":"文件内容"}',
    '{"type":"message","content":"中间话"}',
    '{"type":"result","result":"最终答案"}',
])


class TestCodexGeminiParsing(unittest.TestCase):
    def test_codex_stream_body_and_meta(self):
        body, meta = ba._parse_codex_stream(CODEX_STREAM)
        self.assertIn("第一段", body)
        self.assertIn("结论在这", body)
        self.assertEqual(meta["session_id"], "th_1")
        self.assertEqual(meta["commands"], 1)
        self.assertEqual(meta["file_changes"], 1)
        self.assertEqual(meta["usage"]["output_tokens"], 42)

    def test_codex_stream_empty_returns_raw(self):
        body, meta = ba._parse_codex_stream("纯文本输出，不是 JSONL")
        self.assertEqual(body, "纯文本输出，不是 JSONL")
        self.assertEqual(meta, {})

    def test_codex_failure_uses_codex_hint(self):
        """codex 的 auth 错误必须给 codex 的登录指引，不是 pi/WorkBuddy 的文案。"""
        out = '{"type":"turn.failed","error":{"message":"Not logged in, please run codex login"}}'
        hit = ba.detect_cli_failure_for("codex", out, "", "")
        self.assertIsNotNone(hit)
        self.assertEqual(hit["kind"], "auth")
        self.assertIn("codex login", hit["message"])

    def test_codex_steps(self):
        steps = ba.summarize_steps(CODEX_STREAM, "codex")
        kinds = [s["t"] for s in steps]
        self.assertIn("tool", kinds)
        self.assertIn("done", kinds)

    def test_gemini_stream_body_and_meta(self):
        body, meta = ba._parse_gemini_stream(GEMINI_STREAM)
        self.assertEqual(body, "最终答案")
        self.assertEqual(meta["session_id"], "g_1")
        self.assertEqual(meta["tool_calls"], 1)

    def test_gemini_error_not_spoofed_by_stream_noise(self):
        """事件流里出现 'not logged in' 字样的噪音不算错；结构化 error 才算。"""
        ok = '{"type":"message","content":"文档里写着 not logged in 只是一段话"}'
        self.assertIsNone(ba.detect_cli_failure_for("gemini", ok, "", ""))
        bad = '{"type":"error","message":"not logged in"}'
        hit = ba.detect_cli_failure_for("gemini", bad, "", "")
        self.assertIsNotNone(hit)
        self.assertIn("gemini", hit["message"].lower())

    def test_gemini_steps(self):
        steps = ba.summarize_steps(GEMINI_STREAM, "gemini")
        kinds = [s["t"] for s in steps]
        self.assertIn("tool", kinds)
        self.assertIn("result", kinds)
        self.assertIn("done", kinds)


# ---------------- 4. 静默判死 ----------------
class TestSpawnCollect(unittest.TestCase):
    """_spawn_collect 的看门狗：静默判死、总超时、输出收集。

    用真实子进程验证（python -c 起的测试脚本，不碰任何外部 CLI）。
    """

    def test_collects_output_until_exit(self):
        out, err, code, kind = ba._spawn_collect(
            [sys.executable, "-c", "print('line1'); print('line2')"],
            None, ba.clean_env(), None, hard_timeout=30, idle_timeout=0)
        self.assertEqual(kind, "")
        self.assertEqual(code, 0)
        self.assertIn("line1", out)
        self.assertIn("line2", out)

    def test_idle_timeout_kills_silent_process(self):
        """静默判死：30s 静默子进程被 1s idle 看门狗提前杀掉。"""
        t0 = time.monotonic()
        out, err, code, kind = ba._spawn_collect(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            None, ba.clean_env(), None, hard_timeout=60, idle_timeout=1)
        elapsed = time.monotonic() - t0
        self.assertEqual(kind, "idle")
        self.assertLess(elapsed, 15, f"静默判死应在 1-2s 生效，实际 {elapsed:.1f}s")

    def test_hard_timeout_still_bounds(self):
        """总超时兜底：idle 关闭时，静默进程由 hard 上限收走。"""
        out, err, code, kind = ba._spawn_collect(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            None, ba.clean_env(), None, hard_timeout=1, idle_timeout=0)
        self.assertEqual(kind, "hard")

    def test_stdin_prompt_is_delivered_and_closed(self):
        """提示词经 stdin 递达且写完即关闭（EOF）。"""
        out, err, code, kind = ba._spawn_collect(
            [sys.executable, "-c", "import sys; sys.stdout.write('got:' + sys.stdin.read())"],
            "提示词内容", ba.clean_env(), None, hard_timeout=30, idle_timeout=0)
        self.assertEqual(kind, "")
        self.assertIn("got:提示词内容", out)

    def test_run_job_passes_resume_sid_on_retry(self):
        """重试（attempt>1）且 job 带 prev_session_id → argv 出现 --resume。"""
        captured: list[list[str]] = []

        def fake_spawn(argv, input_text, env, cwd, hard, idle):
            captured.append(list(argv))
            return ("结论", "", 0, "")

        args = argv_args(claude_bin=r"C:\fake\claude.cmd")
        args.max_output = 2000
        args.timeout = 60
        args.idle_timeout = 120
        args.session_mode = "retry"
        args.heartbeat = 0
        job = {"execution_id": "ex1", "attempt": 2, "prev_session_id": "sess-9",
               "project": {"id": "p", "name": "n", "goal": "g", "targets": []},
               "task": {"id": "t", "title": "t", "description": "d", "capability": "agent_task",
                        "risk": "passive", "payload": {}}}
        with mock.patch.object(ba, "_spawn_collect", side_effect=fake_spawn):
            result = ba.run_job(job, "claude", args)
        self.assertTrue(result["ok"])
        argv = captured[0]
        self.assertEqual(argv[argv.index("--resume") + 1], "sess-9")

    def test_run_job_no_resume_on_first_attempt(self):
        """首跑（attempt=1）不续会话：干净上下文执行是刻意保留的默认。"""
        captured: list[list[str]] = []

        def fake_spawn(argv, input_text, env, cwd, hard, idle):
            captured.append(list(argv))
            return ("结论", "", 0, "")

        args = argv_args(claude_bin=r"C:\fake\claude.cmd")
        args.max_output = 2000
        args.timeout = 60
        args.idle_timeout = 120
        args.session_mode = "retry"
        args.heartbeat = 0
        job = {"execution_id": "ex1", "attempt": 1, "prev_session_id": "sess-9",
               "project": {"id": "p", "name": "n", "goal": "g", "targets": []},
               "task": {"id": "t", "title": "t", "description": "d", "capability": "agent_task",
                        "risk": "passive", "payload": {}}}
        with mock.patch.object(ba, "_spawn_collect", side_effect=fake_spawn):
            ba.run_job(job, "claude", args)
        self.assertNotIn("--resume", captured[0])

    def test_run_job_session_mode_off(self):
        """--session-mode off：即使重试也不接旧会话。"""
        captured: list[list[str]] = []

        def fake_spawn(argv, input_text, env, cwd, hard, idle):
            captured.append(list(argv))
            return ("结论", "", 0, "")

        args = argv_args(claude_bin=r"C:\fake\claude.cmd")
        args.max_output = 2000
        args.timeout = 60
        args.idle_timeout = 120
        args.session_mode = "off"
        args.heartbeat = 0
        job = {"execution_id": "ex1", "attempt": 3, "prev_session_id": "sess-9",
               "project": {"id": "p", "name": "n", "goal": "g", "targets": []},
               "task": {"id": "t", "title": "t", "description": "d", "capability": "agent_task",
                        "risk": "passive", "payload": {}}}
        with mock.patch.object(ba, "_spawn_collect", side_effect=fake_spawn):
            ba.run_job(job, "claude", args)
        self.assertNotIn("--resume", captured[0])

    def test_run_job_claude_permission_flag_downgrade(self):
        """旧版 claude 不认识 --permission-prompts：识别后自动摘参重跑。"""
        calls: list[list[str]] = []

        def fake_spawn(argv, input_text, env, cwd, hard, idle):
            calls.append(list(argv))
            if any("--permission-prompts" in a for a in argv):
                return ("", "error: unknown option '--permission-prompts'", 1, "")
            return ("结论", "", 0, "")

        args = argv_args(claude_bin=r"C:\fake\claude.cmd")
        args.max_output = 2000
        args.timeout = 60
        args.idle_timeout = 120
        args.session_mode = "retry"
        args.heartbeat = 0
        job = {"execution_id": "ex1", "attempt": 1,
               "project": {"id": "p", "name": "n", "goal": "g", "targets": []},
               "task": {"id": "t", "title": "t", "description": "d", "capability": "agent_task",
                        "risk": "passive", "payload": {}}}
        with mock.patch.object(ba, "_spawn_collect", side_effect=fake_spawn):
            result = ba.run_job(job, "claude", args)
        self.assertTrue(result["ok"], f"降级重跑后应成功：{result}")
        self.assertTrue(result["data"].get("permission_prompts_dropped"))
        self.assertEqual(len(calls), 2, "第一遍带权限参数、第二遍摘掉")
        self.assertNotIn("--permission-prompts", calls[1])


if __name__ == "__main__":
    unittest.main()
