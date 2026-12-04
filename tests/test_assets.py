"""资产真值库（assets）：跨项目复用、去重、凭据剔除。

守三条底线：
1. **去重由程序算** —— Agent 报「example.com」与「example.com.」应归为一条；
2. **凭据不进资产库** —— 资产跨项目共享，泄进去等于泄给所有项目；
3. **跨项目复用但归属清晰** —— 同一资产可被多个项目引用，各自独立计数。
"""
from __future__ import annotations

import unittest

from backend import assets, db


class TestAssetsDb(unittest.TestCase):
    def setUp(self):
        db.init_db()
        self.pid = "pj_assets_test"
        self.pid2 = "pj_assets_test2"
        for pid in (self.pid, self.pid2):
            if db.q1("SELECT id FROM projects WHERE id=?", (pid,)):
                db.x("DELETE FROM project_assets WHERE project_id=?", (pid,))
                db.x("DELETE FROM projects WHERE id=?", (pid,))
            db.x(
                "INSERT INTO projects(id,name,goal,targets,status,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (pid, "T", "g", "[]", "Draft", db.now(), db.now()),
            )

    def tearDown(self):
        for pid in (self.pid, self.pid2):
            db.x("DELETE FROM project_assets WHERE project_id=?", (pid,))
            db.x("DELETE FROM projects WHERE id=?", (pid,))
        # 清掉本测试造出的资产（按 value 前缀，避开真实数据）
        for row in db.q("SELECT id FROM assets WHERE value LIKE 'test-%' OR value LIKE '%testasset%' OR value='10.9.9.9'"):
            db.x("DELETE FROM project_assets WHERE asset_id=?", (row["id"],))
            db.x("DELETE FROM assets WHERE id=?", (row["id"],))


class TestRecord(TestAssetsDb):
    def test_record_and_list(self):
        aid = assets.record(self.pid, assets.KIND_SUBDOMAIN, "test-a.example.com")
        self.assertTrue(aid)
        items = assets.list_assets(project_id=self.pid)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["value"], "test-a.example.com")

    def test_dedup_same_value(self):
        a = assets.record(self.pid, assets.KIND_SUBDOMAIN, "test-dedup.example.com")
        b = assets.record(self.pid, assets.KIND_SUBDOMAIN, "test-dedup.example.com")
        self.assertEqual(a, b)

    def test_dedup_normalizes_trailing_dot_and_case(self):
        """去重由程序算 —— 写法不同也应是同一条。"""
        a = assets.record(self.pid, assets.KIND_SUBDOMAIN, "Test-Norm.Example.com")
        b = assets.record(self.pid, assets.KIND_SUBDOMAIN, "test-norm.example.com.")
        self.assertEqual(a, b)

    def test_different_kind_is_different_asset(self):
        a = assets.record(self.pid, assets.KIND_SUBDOMAIN, "test-kind.example.com")
        b = assets.record(self.pid, assets.KIND_ENDPOINT, "test-kind.example.com")
        self.assertNotEqual(a, b)

    def test_unknown_kind_falls_back(self):
        aid = assets.record(self.pid, "weird_kind", "test-fallback")
        self.assertTrue(aid)
        got = assets.get(aid)
        self.assertEqual(got["kind"], assets.KIND_OTHER)

    def test_empty_value_ignored(self):
        self.assertEqual(assets.record(self.pid, assets.KIND_IP, ""), "")


class TestSecretExclusion(TestAssetsDb):
    """资产跨项目共享，凭据绝不能进来。"""

    def test_secret_meta_dropped(self):
        aid = assets.record(
            self.pid, assets.KIND_SERVICE, "test-secret-svc",
            meta={"port": 443, "password": "hunter2", "api_token": "abc", "cookie": "s=1"},
        )
        got = assets.get(aid)
        self.assertEqual(got["meta"].get("port"), 443)
        self.assertNotIn("password", got["meta"])
        self.assertNotIn("api_token", got["meta"])
        self.assertNotIn("cookie", got["meta"])

    def test_non_secret_meta_kept(self):
        aid = assets.record(self.pid, assets.KIND_SERVICE, "test-keep-svc",
                            meta={"banner": "nginx", "status": 200})
        got = assets.get(aid)
        self.assertEqual(got["meta"].get("banner"), "nginx")


class TestCrossProjectReuse(TestAssetsDb):
    def test_same_asset_shared_across_projects(self):
        """同一资产被两个项目引用 → assets 表里只有一条，各项目都能看到。"""
        aid = assets.record(self.pid, assets.KIND_SUBDOMAIN, "test-shared.example.com")
        assets.link(self.pid2, aid)
        self.assertEqual(len(assets.list_assets(project_id=self.pid)), 1)
        self.assertEqual(len(assets.list_assets(project_id=self.pid2)), 1)

    def test_coverage_global_counts_all_assets(self):
        """全局视图（project_id=''）要统计全部资产，不能返回 0。"""
        assets.record(self.pid, assets.KIND_SUBDOMAIN, "test-global-a.com")
        assets.record(self.pid2, assets.KIND_IP, "10.9.9.9")
        global_cov = assets.coverage("")
        self.assertGreaterEqual(global_cov["total"], 2)
        self.assertIn(assets.KIND_SUBDOMAIN, global_cov["by_kind"])
        self.assertIn(assets.KIND_IP, global_cov["by_kind"])

    def test_coverage_per_project(self):
        aid = assets.record(self.pid, assets.KIND_SUBDOMAIN, "test-cov.example.com")
        assets.link(self.pid2, aid)
        assets.record(self.pid2, assets.KIND_IP, "10.0.0.1")
        self.assertEqual(assets.coverage(self.pid)["total"], 1)
        self.assertEqual(assets.coverage(self.pid2)["total"], 2)


class TestExtract(TestAssetsDb):
    def test_extract_from_port_scan(self):
        data = {
            "target": "https://admin.test-extract.com:8443/x",
            "server": "nginx/1.24",
            "open": [{"port": 8443, "banner": "nginx"}],
            "addresses": ["93.184.216.34"],
        }
        ids = assets.extract_from_result(self.pid, "port_scan", data)
        self.assertTrue(ids)
        kinds = {a["kind"] for a in assets.list_assets(project_id=self.pid)}
        self.assertIn(assets.KIND_SUBDOMAIN, kinds)
        self.assertIn(assets.KIND_IP, kinds)
        self.assertIn(assets.KIND_SERVICE, kinds)

    def test_extract_from_path_discover(self):
        data = {"target": "http://test-paths.com", "found": [{"path": "/admin", "status": 200, "length": 10}]}
        assets.extract_from_result(self.pid, "path_discover", data)
        eps = [a for a in assets.list_assets(project_id=self.pid) if a["kind"] == assets.KIND_ENDPOINT]
        self.assertTrue(eps)
        self.assertIn("/admin", eps[0]["value"])

    def test_extract_idempotent(self):
        data = {"target": "http://test-idem.com", "open": [{"port": 80}]}
        assets.extract_from_result(self.pid, "port_scan", data)
        n1 = len(assets.list_assets(project_id=self.pid))
        assets.extract_from_result(self.pid, "port_scan", data)
        n2 = len(assets.list_assets(project_id=self.pid))
        self.assertEqual(n1, n2, "重复抽取不应新增资产")

    def test_extract_ignores_empty(self):
        self.assertEqual(assets.extract_from_result(self.pid, "port_scan", {}), [])
        self.assertEqual(assets.extract_from_result("", "port_scan", {"target": "x"}), [])

    def test_fingerprint_not_in_value(self):
        """指纹记进 meta，不混进 service 的 value（否则升级即多一条资产）。"""
        data = {"target": "http://test-fp.com", "server": "nginx/1.24"}
        assets.extract_from_result(self.pid, "http_probe", data)
        svcs = [a for a in assets.list_assets(project_id=self.pid) if a["kind"] == assets.KIND_SERVICE]
        for s in svcs:
            self.assertNotIn("nginx", s["value"])

    def test_known_hosts(self):
        assets.record(self.pid, assets.KIND_SUBDOMAIN, "test-known.com")
        hosts = assets.known_hosts(self.pid)
        self.assertIn("test-known.com", hosts)


class TestExtractFromFindings(TestAssetsDb):
    """外部 Agent 的 findings 是资产的主要来源（见 assets.py 尾部注释）。

    渗透类 finding 的 location 常常只有路径没有主机（「POST /user_login.php
    （id/password）」「/phpinfo.php:112,735」）—— 主机必须兜底到项目授权目标，
    否则「发现 27 条、资产 0 条」。
    """

    def setUp(self):
        super().setUp()
        db.x("UPDATE projects SET targets=? WHERE id=?",
             ('["https://www.testasset-target.com/user_login.php"]', self.pid))

    def test_path_of_location_variants(self):
        self.assertEqual(assets._path_of_location("POST /user_login.php（id/password 表单）"), "/user_login.php")
        self.assertEqual(assets._path_of_location("/phpinfo.php:112,735"), "/phpinfo.php")
        self.assertEqual(assets._path_of_location("/admin?id=1"), "/admin")
        self.assertEqual(assets._path_of_location("TLS 配置（443/tcp）"), "")  # 不是路径
        self.assertEqual(assets._path_of_location(""), "")

    def test_findings_without_target_fall_back_to_project_host(self):
        data = {"findings": [
            {"title": "登录端抗自动化不足", "severity": "medium",
             "location": "POST /user_login.php（id/password 表单）"},
            {"title": "phpinfo 未鉴权", "severity": "medium",
             "location": "/phpinfo.php:112,735"},
        ]}
        ids = assets.extract_from_result(self.pid, "agent_task", data)
        self.assertTrue(ids, "findings 位置无主机时必须兜底到项目目标，不能静默丢弃")
        values = {a["value"] for a in assets.list_assets(project_id=self.pid)}
        self.assertIn("www.testasset-target.com/user_login.php", values)
        self.assertIn("www.testasset-target.com/phpinfo.php", values)
        kinds = {a["kind"] for a in assets.list_assets(project_id=self.pid)}
        self.assertIn(assets.KIND_ROOT_DOMAIN, kinds)  # testasset-target.com
        self.assertIn(assets.KIND_SUBDOMAIN, kinds)    # www.testasset-target.com

    def test_backfill_is_idempotent(self):
        od = '{"findings":[{"title":"目录遍历","severity":"high","location":"/admin"}]}'
        db.x(
            "INSERT INTO tasks(id,project_id,title,capability,status,attempts,output,output_data,created_at,updated_at) "
            "VALUES('tk_bf1',?,'发现任务','agent_task','Completed',1,'',?,?,?)",
            (self.pid, od, db.now(), db.now()),
        )
        n1 = assets.backfill_project(self.pid)
        self.assertGreater(n1, 0, "已完成任务的 findings 必须能回填进资产库")
        n2 = assets.backfill_project(self.pid)
        total = len(assets.list_assets(project_id=self.pid))
        self.assertEqual(n2, total, "回填幂等：第二次不再新增")
        db.x("DELETE FROM tasks WHERE id='tk_bf1'")


class TestPurgeProjectAssets(unittest.TestCase):
    """删项目要连资产关联一起清 —— 但**不能**碰其他项目还在用的资产。

    这条容易写错成两种极端：
    - 只删 `projects` 行：`project_assets` 变成指向不存在项目的死链，
      `assets` 里堆着没人能看到的垃圾，`/api/assets` 全局总数还把它们算进去；
    - 顺手 `DELETE FROM assets WHERE id IN (...)`：把跨项目共享的真值删了，
      另一个项目的资产表会凭空少几条 —— 这正是「共享真值库」最怕的事故。
    """

    def setUp(self):
        db.init_db()
        from backend import api  # 延迟导入：api 会注册全局路由，模块级导入会拖慢全量测试启动

        self.api = api
        self.pids = ("pj_purge_a", "pj_purge_b")
        for pid in self.pids:
            db.x("DELETE FROM project_assets WHERE project_id=?", (pid,))
            db.x("DELETE FROM projects WHERE id=?", (pid,))
            db.x(
                "INSERT INTO projects(id,name,goal,targets,status,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (pid, "T", "g", "[]", "Draft", db.now(), db.now()),
            )

    def tearDown(self):
        for pid in self.pids:
            db.x("DELETE FROM project_assets WHERE project_id=?", (pid,))
            db.x("DELETE FROM projects WHERE id=?", (pid,))
        for row in db.q("SELECT id FROM assets WHERE value LIKE 'purge-%'"):
            db.x("DELETE FROM project_assets WHERE asset_id=?", (row["id"],))
            db.x("DELETE FROM assets WHERE id=?", (row["id"],))

    def test_solo_asset_row_is_reclaimed(self):
        aid = assets.record(self.pids[0], assets.KIND_SUBDOMAIN, "purge-solo.com")
        self.assertTrue(aid)
        self.api._purge_project(self.pids[0])
        self.assertIsNone(assets.get(aid), "只被这个项目引用的资产应被回收")

    def test_shared_asset_survives(self):
        aid = assets.record(self.pids[0], assets.KIND_ROOT_DOMAIN, "purge-shared.com")
        assets.link(self.pids[1], aid)
        self.api._purge_project(self.pids[0])
        self.assertIsNotNone(assets.get(aid), "另一个项目还引用着，绝不能删")
        values = [a["value"] for a in assets.list_assets(project_id=self.pids[1])]
        self.assertIn("purge-shared.com", values)
        # 死链也必须断干净，否则 B 项目的资产表会把 A 的关联算进来
        self.assertEqual(db.q1("SELECT 1 AS x FROM project_assets WHERE project_id=?", (self.pids[0],)), None)

    def test_purge_without_assets_is_safe(self):
        self.api._purge_project(self.pids[0])
        self.assertIsNone(db.q1("SELECT id FROM projects WHERE id=?", (self.pids[0],)))


if __name__ == "__main__":
    unittest.main()
