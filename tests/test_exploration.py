"""探索图（exploration）与目标驱动循环（loop）。

两条主线：
1. **探索图**：资产级覆盖账本 —— vulnerable / suspected / tested / discovered
   四态判定，finding 按 target/location 归到资产（与 assets.extract 同口径）；
2. **循环裁决**：next_round_decision 的三个门槛（有成功、轮次上限、未覆盖数），
   以及主 Agent 续轮计划的空计划出口（round_done）。

安全约定：tests/__init__.py 把数据目录指到临时目录，绝不碰真实 data/。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import assets, db, exploration
from backend.master import agent_plan

ROSTER = [
    {"id": "ag_a", "name": "DeepSeek Harness", "is_master": True,
     "capabilities": ["agent_task"], "meta": {}, "max_concurrency": 1,
     "accept": ["read", "write", "exec"], "strengths": "", "skills": [],
     "endpoint": "", "performance": {"recent": 0}},
]


def _mk_project(pid: str, targets: list[str]) -> None:
    db.insert(
        "INSERT INTO projects(id,name,goal,targets,mode,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
        (pid, "循环测试", "授权评估", db.jdumps(targets), "agent", db.now(), db.now()),
    )


def _mk_task(pid: str, tid: str, title: str, output_data: str = "{}",
             asset_ids: list[str] | None = None, status: str = "Completed") -> None:
    meta = {"asset_ids": asset_ids or []}
    db.insert(
        "INSERT INTO tasks(id,project_id,title,capability,status,attempts,output,output_data,meta,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (tid, pid, title, "agent_task", status, 1, "", output_data, db.jdumps(meta), db.now(), db.now()),
    )


def _clear_assets() -> None:
    """assets / project_assets 是跨项目全局真值表，reset_all 不清 —— 测试自己清。"""
    db.x("DELETE FROM project_assets")
    db.x("DELETE FROM assets")


class TestExplorationLedger(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        _clear_assets()
        self.pid = "pj_loop"
        _mk_project(self.pid, ["https://www.loop-test.com/login"])

    def tearDown(self):
        db.reset_all()
        _clear_assets()

    def _seed_assets(self):
        # 四类状态各一条 endpoint + 主机
        assets.record(self.pid, assets.KIND_ROOT_DOMAIN, "loop-test.com")
        assets.record(self.pid, assets.KIND_SUBDOMAIN, "www.loop-test.com")
        e_vuln = assets.record(self.pid, assets.KIND_ENDPOINT, "www.loop-test.com/phpinfo.php")
        e_susp = assets.record(self.pid, assets.KIND_ENDPOINT, "www.loop-test.com/admin")
        e_tested = assets.record(self.pid, assets.KIND_ENDPOINT, "www.loop-test.com/login")
        e_disc = assets.record(self.pid, assets.KIND_ENDPOINT, "www.loop-test.com/backup.zip")
        return e_vuln, e_susp, e_tested, e_disc

    def test_four_statuses(self):
        e_vuln, e_susp, e_tested, e_disc = self._seed_assets()
        # 任务碰过 phpinfo（confirmed 发现）+ login（无发现）；admin 只有疑似发现、没人碰
        _mk_task(self.pid, "tk_1", "路径探测", asset_ids=[e_vuln, e_tested])
        _mk_task(self.pid, "tk_2", "漏洞验证",
                 output_data='{"findings":[{"title":"phpinfo 未鉴权","severity":"medium",'
                             '"confidence":"confirmed","location":"/phpinfo.php"}]}',
                 asset_ids=[e_vuln])
        _mk_task(self.pid, "tk_3", "疑似发现",
                 output_data='{"findings":[{"title":"后台疑似存在","severity":"low",'
                             '"confidence":"suspected","location":"/admin"}]}')
        led = exploration.ledger(self.pid)
        status = {a["value"]: a["status"] for a in led["assets"]}
        self.assertEqual(status["www.loop-test.com/phpinfo.php"], "vulnerable")
        self.assertEqual(status["www.loop-test.com/admin"], "suspected")
        self.assertEqual(status["www.loop-test.com/login"], "tested")
        self.assertEqual(status["www.loop-test.com/backup.zip"], "discovered")
        s = led["summary"]
        # discovered = backup.zip + 主机级资产（subdomain www、root_domain）——
        # 主机级没有任务直接碰过就停在 discovered，这是按资产的精确口径
        self.assertEqual((s["vulnerable"], s["suspected"], s["tested"], s["discovered"]), (1, 1, 1, 3))

    def test_untested_assets_only_actionable_kinds(self):
        self._seed_assets()
        untested = exploration.untested_assets(self.pid)
        values = {a["value"] for a in untested}
        # 四个 endpoint 全部 discovered + subdomain www 可行动；root_domain 不算缺口
        self.assertEqual(values, {
            "www.loop-test.com/phpinfo.php", "www.loop-test.com/admin",
            "www.loop-test.com/login", "www.loop-test.com/backup.zip",
            "www.loop-test.com",
        })
        self.assertNotIn("loop-test.com", values)

    def test_empty_project_ledger_is_empty(self):
        led = exploration.ledger("pj_nosuch")
        self.assertEqual(led["assets"], [])
        self.assertEqual(led["summary"]["total"], 0)


class TestNextRoundDecision(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        _clear_assets()
        self.pid = "pj_loop2"
        _mk_project(self.pid, ["https://www.loop-test.com/login"])

    def tearDown(self):
        db.reset_all()
        _clear_assets()

    def _seed_one_untested(self):
        assets.record(self.pid, assets.KIND_ENDPOINT, "www.loop-test.com/backup.zip")

    def test_no_continue_when_all_failed(self):
        self._seed_one_untested()
        self.assertIsNone(exploration.next_round_decision(self.pid, ok=0, failed=3))

    def test_continue_when_untested_and_round_available(self):
        self._seed_one_untested()
        d = exploration.next_round_decision(self.pid, ok=2, failed=0)
        self.assertIsNotNone(d)
        self.assertEqual(d["round"], 2)
        self.assertEqual(len(d["untested"]), 1)

    def test_max_rounds_stops_loop(self):
        self._seed_one_untested()
        db.set_setting(f"loop.round:{self.pid}", "2")
        self.assertIsNone(exploration.next_round_decision(self.pid, ok=2, failed=0))

    def test_fully_covered_stops_loop(self):
        # 唯一资产已被测过 → 无未覆盖 → 收尾
        aid = assets.record(self.pid, assets.KIND_ENDPOINT, "www.loop-test.com/login")
        _mk_task(self.pid, "tk_x", "全测了", asset_ids=[aid])
        self.assertIsNone(exploration.next_round_decision(self.pid, ok=1, failed=0))

    def test_disabled_switch_stops_loop(self):
        self._seed_one_untested()
        db.set_setting("loop.auto_continue", "false")
        self.assertIsNone(exploration.next_round_decision(self.pid, ok=2, failed=0))


class TestAgentPlanRoundSupport(unittest.TestCase):
    def test_parse_accepts_empty_plan_as_round_done(self):
        text = '```json\n{"summary": "目标已达成", "steps": []}\n```'
        plan = agent_plan.parse(text, ROSTER, ROSTER, allow_empty=True)
        self.assertIsNotNone(plan)
        self.assertTrue(plan["round_done"])
        self.assertEqual(plan["steps"], [])

    def test_parse_empty_plan_rejected_without_allow_empty(self):
        text = '```json\n{"summary": "目标已达成", "steps": []}\n```'
        self.assertIsNone(agent_plan.parse(text, ROSTER, ROSTER))

    def test_build_prompt_contains_round_note(self):
        project = {"id": "pj_x", "name": "N", "goal": "G", "targets": ["https://a.com"], "mode": "agent"}
        note = "## 目标驱动循环 · 第 2 轮\n未覆盖资产：/backup.zip"
        prompt = agent_plan.build_prompt(project, ROSTER, round_note=note)
        self.assertIn("目标驱动循环 · 第 2 轮", prompt)
        self.assertIn("/backup.zip", prompt)
        # 不带 round_note 时不含循环章节
        prompt_plain = agent_plan.build_prompt(project, ROSTER)
        self.assertNotIn("目标驱动循环", prompt_plain)


if __name__ == "__main__":
    unittest.main()
