"""「已发现了什么」：资产来源反查 + 发现清单（看板点开那一层）。

用户的原话是「这里可以点开查看已经发现的东西吗」—— 原来卡片上只有
「资产 12 个」这种计数，点不开、也看不出是谁发现的。

这里守三件事：
1. 资产能指回来源任务（否则点开只是一堆字符串）；
2. 发现清单和报告用**同一份**聚合口径（两处一旦分叉，看板说 5 个、
   报告说 3 个，用户没法判断信谁）；
3. 两个接口都真的注册上了路由（前端点开时不能 404）。
"""
from __future__ import annotations

import unittest

from backend import api, assets, db
from backend.master import reporter


class _Base(unittest.TestCase):
    pid = "pj_discover_test"

    def setUp(self):
        db.init_db()
        self._clean()
        db.x(
            "INSERT INTO projects(id,name,goal,targets,status,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (self.pid, "发现验证", "g", "[]", "Draft", db.now(), db.now()),
        )

    def _clean(self):
        db.x("DELETE FROM task_edges WHERE task_id IN (SELECT id FROM tasks WHERE project_id=?)", (self.pid,))
        db.x("DELETE FROM tasks WHERE project_id=?", (self.pid,))
        db.x("DELETE FROM project_assets WHERE project_id=?", (self.pid,))
        db.x("DELETE FROM projects WHERE id=?", (self.pid,))

    def tearDown(self):
        ids = [r["id"] for r in db.q(
            "SELECT id FROM assets WHERE value LIKE 'disc-%' OR value LIKE '%.disc-test.local'")]
        for aid in ids:
            db.x("DELETE FROM project_assets WHERE asset_id=?", (aid,))
            db.x("DELETE FROM assets WHERE id=?", (aid,))
        self._clean()


class TestAssetSources(_Base):
    def test_asset_points_back_to_discovering_task(self):
        aid = assets.record(self.pid, assets.KIND_ROOT_DOMAIN, "disc-test.local")
        db.x(
            "INSERT INTO tasks(id,project_id,title,capability,status,meta,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            ("tk_found", self.pid, "指纹识别", "http_probe", "Completed",
             db.jdumps({"asset_ids": [aid]}), db.now(), db.now()),
        )
        src = assets.sources_by_asset(self.pid)
        self.assertEqual(src[aid][0]["task_id"], "tk_found", "资产要能指回发现它的任务")
        self.assertEqual(src[aid][0]["title"], "指纹识别")

    def test_unclaimed_asset_has_no_source(self):
        aid = assets.record(self.pid, assets.KIND_IP, "disc-10.9.9.9")
        self.assertNotIn(aid, assets.sources_by_asset(self.pid),
                         "没被任何任务记录的资产不该凭空编一个来源")

    def test_project_isolation(self):
        """别的项目的任务不能成为本项目的来源。"""
        db.x(
            "INSERT INTO projects(id,name,goal,targets,status,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            ("pj_other_disc", "别的项目", "g", "[]", "Draft", db.now(), db.now()),
        )
        try:
            aid = assets.record(self.pid, assets.KIND_SUBDOMAIN, "disc-sub.disc-test.local")
            db.x(
                "INSERT INTO tasks(id,project_id,title,capability,status,meta,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                ("tk_other", "pj_other_disc", "别人的任务", "http_probe", "Completed",
                 db.jdumps({"asset_ids": [aid]}), db.now(), db.now()),
            )
            self.assertEqual(assets.sources_by_asset(self.pid), {})
        finally:
            db.x("DELETE FROM tasks WHERE project_id='pj_other_disc'")
            db.x("DELETE FROM projects WHERE id='pj_other_disc'")


class TestFindings(unittest.TestCase):
    """发现清单：与报告同源、按 (标题,详情) 去重、保留最先发现的任务。"""

    pid = "pj_findings_test"

    def setUp(self):
        db.init_db()
        self._clean()
        db.x(
            "INSERT INTO projects(id,name,goal,targets,status,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (self.pid, "发现清单", "g", "[]", "Draft", db.now(), db.now()),
        )

    def _clean(self):
        db.x("DELETE FROM tasks WHERE project_id=?", (self.pid,))
        db.x("DELETE FROM projects WHERE id=?", (self.pid,))

    def tearDown(self):
        self._clean()

    def _task(self, tid: str, findings: list[dict], title: str = "") -> None:
        db.x(
            "INSERT INTO tasks(id,project_id,title,capability,status,output_data,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (tid, self.pid, title or tid, "agent_task", "Completed",
             db.jdumps({"findings": findings}), db.now(), db.now()),
        )

    def test_findings_carry_source_task_and_severity(self):
        self._task("tk_f1", [{"title": "SQL 注入", "detail": "id 参数可注入", "severity": "high"}],
                   title="注入测试")
        items = reporter.collect_findings(self.pid)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "SQL 注入")
        self.assertEqual(items[0]["task"], "注入测试")
        self.assertTrue(items[0]["evidence"], "每条发现都要能溯源到任务")

    def test_duplicates_collapse_to_first_discoverer(self):
        """risk_assess 会把上游发现抄一遍，不能算成两个漏洞。

        标题归一化合并后保留最先发现的任务为第一来源，后续验证来源追加记录：
        报告「来源」列写成「爆破、风险评估」，溯源更完整。
        """
        self._task("tk_a", [{"title": "弱口令", "detail": "admin/123456"}], title="爆破")
        self._task("tk_b", [{"title": "弱口令", "detail": "admin/123456"}], title="风险评估")
        items = reporter.collect_findings(self.pid)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["task"], "爆破、风险评估", "首来源在前，验证来源追加")

    def test_empty_is_empty_not_error(self):
        self.assertEqual(reporter.collect_findings(self.pid), [])

    def test_report_uses_same_collection(self):
        """build_context 必须复用 collect_findings —— 两处口径分叉就没法解释。"""
        self._task("tk_c", [{"title": "目录遍历", "detail": "/../../etc/passwd"}])
        ctx = reporter.build_context(self.pid)
        self.assertEqual([f["title"] for f in ctx["findings"]],
                         [f["title"] for f in reporter.collect_findings(self.pid)])


class TestRoutesRegistered(unittest.TestCase):
    def test_asset_and_findings_routes_exist(self):
        pats = [p.pattern for _, p, _ in api.ROUTES]
        self.assertTrue(any("assets" in p and "projects" in p for p in pats),
                        "项目资产接口不见了，点开卡片会 404")
        self.assertTrue(any("findings" in p and "projects" in p for p in pats),
                        "发现清单接口没注册，弹层的「发现」页签会一直空")
