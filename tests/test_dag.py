"""DAG 纯图计算：分层、环检测、就绪判定、后代查询。"""
from __future__ import annotations

import unittest

from backend import dag


def edges(*pairs):
    return [{"task_id": t, "depends_on": d} for t, d in pairs]


class TestBuildEdges(unittest.TestCase):
    def test_groups_multiple_dependencies(self):
        g = dag.build_edges(edges(("b", "a"), ("c", "a"), ("c", "b")))
        self.assertEqual(g["b"], {"a"})
        self.assertEqual(g["c"], {"a", "b"})

    def test_dedupes_repeated_edge(self):
        g = dag.build_edges(edges(("b", "a"), ("b", "a")))
        self.assertEqual(g["b"], {"a"})

    def test_empty(self):
        self.assertEqual(dict(dag.build_edges([])), {})


class TestDetectCycle(unittest.TestCase):
    def test_linear_chain_has_no_cycle(self):
        ids = ["a", "b", "c"]
        deps = dag.build_edges(edges(("b", "a"), ("c", "b")))
        self.assertIsNone(dag.detect_cycle(ids, deps))

    def test_self_loop_is_cycle(self):
        ids = ["a", "b"]
        deps = dag.build_edges(edges(("a", "a"), ("b", "a")))
        found = dag.detect_cycle(ids, deps)
        self.assertIsNotNone(found)
        self.assertIn("a", found)

    def test_three_node_cycle(self):
        ids = ["a", "b", "c"]
        deps = dag.build_edges(edges(("a", "c"), ("b", "a"), ("c", "b")))
        self.assertIsNotNone(dag.detect_cycle(ids, deps))

    def test_diamond_has_no_cycle(self):
        ids = ["a", "b", "c", "d"]
        deps = dag.build_edges(edges(("b", "a"), ("c", "a"), ("d", "b"), ("d", "c")))
        self.assertIsNone(dag.detect_cycle(ids, deps))


class TestLayers(unittest.TestCase):
    def test_diamond_layers(self):
        ids = ["a", "b", "c", "d"]
        deps = dag.build_edges(edges(("b", "a"), ("c", "a"), ("d", "b"), ("d", "c")))
        got = dag.layers(ids, deps)
        self.assertEqual(got, {"a": 0, "b": 1, "c": 1, "d": 2})

    def test_wide_fanout_same_layer(self):
        ids = ["root", "x", "y", "z"]
        deps = dag.build_edges(edges(("x", "root"), ("y", "root"), ("z", "root")))
        got = dag.layers(ids, deps)
        self.assertEqual({got["x"], got["y"], got["z"]}, {1})

    def test_isolated_node_is_layer_zero(self):
        self.assertEqual(dag.layers(["solo"], {}), {"solo": 0})


class TestReadyIds(unittest.TestCase):
    def _tasks(self, **statuses):
        return [{"id": k, "status": v} for k, v in statuses.items()]

    def test_unblocked_ready_task(self):
        deps = dag.build_edges(edges(("b", "a")))
        tasks = self._tasks(a="Completed", b="Ready")
        self.assertEqual(dag.ready_ids(tasks, deps), ["b"])

    def test_dependent_waits_for_parent(self):
        deps = dag.build_edges(edges(("b", "a")))
        tasks = self._tasks(a="Running", b="Ready")
        self.assertEqual(dag.ready_ids(tasks, deps), [])

    def test_only_schedulable_states(self):
        deps = dag.build_edges([])
        tasks = self._tasks(a="Completed", b="Running", c="Waiting Approval", d="Ready")
        self.assertEqual(dag.ready_ids(tasks, deps), ["d"])

    def test_missing_parent_is_ignored(self):
        """依赖指向已删除的任务时，不能把子任务永久锁死。"""
        deps = dag.build_edges(edges(("b", "ghost")))
        tasks = self._tasks(b="Ready")
        self.assertEqual(dag.ready_ids(tasks, deps), ["b"])


class TestDescendants(unittest.TestCase):
    def test_collects_transitive(self):
        ids = ["a", "b", "c", "d"]
        deps = dag.build_edges(edges(("b", "a"), ("c", "b"), ("d", "a")))
        self.assertEqual(sorted(dag.descendants(ids, deps, "a")), ["b", "c", "d"])

    def test_leaf_has_no_descendants(self):
        deps = dag.build_edges(edges(("b", "a")))
        self.assertEqual(dag.descendants(["a", "b"], deps, "b"), [])


if __name__ == "__main__":
    unittest.main()
