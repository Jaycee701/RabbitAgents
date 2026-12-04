"""攻击流程图：分层、补边、主机去重、空态判定、结构指纹稳定。

全部跑在真实 SQLite 上（db.init_db + reset_all），不 mock：
这张图的价值全在「边连得对不对」，mock 掉数据源就测不出补边规则。
"""
from __future__ import annotations

import json
import unittest

from backend import api, assets, attackgraph, db


class _Ctx:
    """最小 ctx：只实现路由用到的 error()。"""

    def __init__(self):
        self.body = {}
        self.query = {}

    def error(self, message, code=400):
        return {"error": message, "code": code}


class GraphTestBase(unittest.TestCase):
    pid = "pj_graph"

    def setUp(self):
        db.init_db()
        db.reset_all()
        # reset_all 刻意不清资产表（assets 是跨项目共享的真值库）。
        # 但本文件每个用例都在造「某项目有哪些资产」，残留会直接串味：
        # 上一个用例的 endpoint 会出现在下一个用例的图里。
        db.x("DELETE FROM project_assets")
        db.x("DELETE FROM assets")
        db.x(
            "INSERT INTO projects(id,name,goal,targets,status,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (self.pid, "攻击图测试", "看路径", json.dumps(["http://www.example.test"]),
             "Completed", db.now(), db.now()),
        )

    # ---- 造数据的小工具 ----
    def asset(self, kind, value, parent_id=""):
        return assets.record(self.pid, kind, value, parent_id=parent_id)

    def task(self, tid="tk_1", status="Completed", asset_ids=None, findings=None,
             title="探测任务"):
        db.x(
            "INSERT INTO tasks(id,project_id,title,capability,status,output_data,meta,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (tid, self.pid, title, "agent_task", status,
             json.dumps({"findings": findings or []}, ensure_ascii=False),
             json.dumps({"asset_ids": asset_ids or []}), db.now(), db.now()),
        )

    def finding(self, title, target, severity="medium", confidence="suspected"):
        return {"title": title, "target": target, "severity": severity,
                "confidence": confidence, "detail": "细节"}


class TestEmptyStates(GraphTestBase):
    def test_empty_project(self):
        g = attackgraph.build(self.pid)
        self.assertEqual(g["nodes"], [])
        self.assertEqual(g["edges"], [])
        self.assertEqual(g["empty"]["reason"], "no-data")
        self.assertFalse(g["empty"]["can_backfill"])  # 没有完成的任务，补抽也抽不出东西

    def test_empty_with_completed_task_offers_backfill(self):
        self.task()
        g = attackgraph.build(self.pid)
        self.assertEqual(g["empty"]["reason"], "no-data")
        self.assertTrue(g["empty"]["can_backfill"])

    def test_assets_only(self):
        self.asset("root_domain", "example.test")
        g = attackgraph.build(self.pid)
        self.assertEqual(g["empty"]["reason"], "assets-only")
        self.assertEqual(len(g["nodes"]), 1)
        self.assertEqual(g["stats"]["coverage"], 0.0)

    def test_findings_only(self):
        self.task(findings=[self.finding("登录表单无 CSRF", "http://www.example.test/login.php")])
        g = attackgraph.build(self.pid)
        self.assertEqual(g["empty"]["reason"], "findings-only")
        self.assertTrue(g["empty"]["can_backfill"])
        # 没有资产也要有节点和边：推断主机把发现接住，否则图是一堆散点
        hosts = [n for n in g["nodes"] if n["synthetic"]]
        self.assertTrue(hosts)
        self.assertEqual(hosts[0]["label"], "www.example.test")
        self.assertTrue(any(e["kind"] == "finding" for e in g["edges"]))


class TestEdges(GraphTestBase):
    def test_parent_child_is_discovered_edge(self):
        root = self.asset("root_domain", "example.test")
        sub = self.asset("subdomain", "www.example.test", parent_id=root)
        g = attackgraph.build(self.pid)
        kinds = {(e["from"], e["to"]): e["kind"] for e in g["edges"]}
        self.assertEqual(kinds.get((f"a:{root}", f"a:{sub}")), "discovered")

    def test_endpoint_resolves_to_host(self):
        self.asset("subdomain", "www.example.test")
        ep = self.asset("endpoint", "http://www.example.test/a.php")
        g = attackgraph.build(self.pid)
        inbound = [e for e in g["edges"] if e["to"] == f"a:{ep}"]
        self.assertEqual(len(inbound), 1)
        self.assertEqual(inbound[0]["kind"], "resolve")
        by_id = {n["id"]: n for n in g["nodes"]}
        self.assertEqual(by_id[inbound[0]["from"]]["label"], "www.example.test")

    def test_finding_hangs_on_matching_endpoint(self):
        self.asset("subdomain", "www.example.test")
        ep = self.asset("endpoint", "http://www.example.test/a.php")
        self.task(findings=[self.finding("未鉴权", "http://www.example.test/a.php",
                                         severity="high", confidence="confirmed")])
        g = attackgraph.build(self.pid)
        fnode = next(n for n in g["nodes"] if n["type"] == "finding")
        edge = next(e for e in g["edges"] if e["to"] == fnode["id"])
        self.assertEqual(edge["from"], f"a:{ep}")
        self.assertEqual(edge["kind"], "finding")
        self.assertEqual(fnode["state"], "vulnerable")
        self.assertEqual(fnode["layer"], attackgraph._FINDING_LAYER)

    def test_finding_falls_back_to_project_host(self):
        # target 不带主机（渗透类 finding 常见写法）→ 挂项目主主机，不能丢
        self.asset("subdomain", "www.example.test")
        self.task(findings=[self.finding("POST /login 无 CSRF", "POST /login.php")])
        g = attackgraph.build(self.pid)
        fnode = next(n for n in g["nodes"] if n["type"] == "finding")
        edge = next(e for e in g["edges"] if e["to"] == fnode["id"])
        self.assertEqual(edge["kind"], "finding")


class TestHostNormalisation(GraphTestBase):
    def test_annotated_values_display_clean(self):
        aid = self.asset("ip", "59.1.2.3 (www.example.test)")
        g = attackgraph.build(self.pid)
        node = next(n for n in g["nodes"] if n["id"] == f"a:{aid}")
        self.assertEqual(node["label"], "59.1.2.3")
        self.assertEqual(node["value"], "59.1.2.3 (www.example.test)")  # 原值保留，供排查

    def test_same_host_spellings_merge(self):
        self.asset("subdomain", "www.example.test")
        self.asset("subdomain", "www.example.test (59.1.2.3)")
        g = attackgraph.build(self.pid)
        hosts = [n for n in g["nodes"] if n["label"] == "www.example.test"]
        self.assertEqual(len(hosts), 1, "同一台机器的两种写法应该合并成一个节点")

    def test_annotated_ip_adds_resolves_edge(self):
        self.asset("subdomain", "www.example.test")
        self.asset("subdomain", "www.example.test (59.1.2.3)")
        g = attackgraph.build(self.pid)
        kinds = {e["kind"] for e in g["edges"]}
        self.assertIn("resolves_to", kinds)
        # IP 节点不能是空壳
        ip = next(n for n in g["nodes"] if n["label"] == "59.1.2.3")
        self.assertTrue(any(e["to"] == ip["id"] or e["from"] == ip["id"] for e in g["edges"]))

    def test_layers_are_fixed(self):
        root = self.asset("root_domain", "example.test")
        sub = self.asset("subdomain", "www.example.test", parent_id=root)
        self.asset("service", "www.example.test:443", parent_id=sub)
        ep = self.asset("endpoint", "https://www.example.test/a", parent_id=sub)
        self.task(asset_ids=[ep],
                  findings=[self.finding("XSS", "https://www.example.test/a",
                                         severity="high", confidence="confirmed")])
        g = attackgraph.build(self.pid)
        layers = {n["type"] + ":" + str(n["kind"]): n["layer"] for n in g["nodes"]}
        self.assertEqual(layers["asset:root_domain"], 0)
        self.assertEqual(layers["asset:subdomain"], 1)
        self.assertEqual(layers["asset:service"], 2)
        self.assertEqual(layers["asset:endpoint"], 3)
        self.assertEqual(layers["finding:finding"], 4)
        self.assertEqual(g["layers"], list(attackgraph.LAYERS))


class TestSignature(GraphTestBase):
    def test_same_data_same_signature(self):
        self.asset("root_domain", "example.test")
        self.task(findings=[self.finding("A", "http://www.example.test/a")])
        self.assertEqual(attackgraph.build(self.pid)["signature"],
                         attackgraph.build(self.pid)["signature"])

    def test_signature_changes_when_structure_changes(self):
        self.asset("root_domain", "example.test")
        first = attackgraph.build(self.pid)["signature"]
        self.asset("subdomain", "www.example.test")
        second = attackgraph.build(self.pid)["signature"]
        self.assertNotEqual(first, second)

    def test_finding_id_is_stable(self):
        self.task(findings=[self.finding("同一条", "http://www.example.test/a")])
        a = attackgraph.build(self.pid)["nodes"]
        b = attackgraph.build(self.pid)["nodes"]
        self.assertEqual([n["id"] for n in a], [n["id"] for n in b])


class TestApiRoute(GraphTestBase):
    def test_missing_project_returns_404(self):
        r = api.api_project_attack_graph(_Ctx(), "pj_nope")
        self.assertIn("error", r)
        self.assertEqual(r["code"], 404)

    def test_returns_graph_for_existing_project(self):
        self.asset("root_domain", "example.test")
        r = api.api_project_attack_graph(_Ctx(), self.pid)
        self.assertIn("nodes", r)
        self.assertEqual(r["project_id"], self.pid)


if __name__ == "__main__":
    unittest.main()
