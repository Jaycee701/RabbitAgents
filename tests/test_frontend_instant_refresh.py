"""前端「即时刷新」分流规则（frontend/app.js 的 isInstantEvent）。

用户反馈第 1 条「分配完任务需要刷新才能显示」的根因就在这里：SSE 事件
全走 900ms 去抖，事件不是没发，是被攒进下一个窗口。

修的时候先用了「即时事件白名单」，结果手动重排发的是 ``task.retry_manual``，
不在名单里 —— 点完重排界面要等 900ms 才动，等于没修。白名单的错误方向是
「新事件默认慢」，而调度类事件最怕慢。

所以规则改成黑名单：只有累积型内容（记忆、报告、配置、审批记录）慢刷，
其余一律即时。这个测试从 app.js 里把前缀表读出来验，避免测试和实现各写一份。
"""
from __future__ import annotations

import re
import unittest

from tests import frontend_js
from pathlib import Path

# 前端已拆成 app-*.js，统一从 tests.frontend_js() 取拼接全文
APP_JS = None

# 必须即时的事件：改的是「谁在做 / 做到哪」，用户正盯着看。
MUST_BE_INSTANT = [
    "task.assigned",
    "task.claimed",
    "task.requeued",
    "task.retrying",
    "task.revived",
    "task.retry_manual",     # 用户点「重排」当场就该动
    "task.created_manual",   # 手工加任务
    "task.completed",
    "task.failed",
    "task.blocked",
    "task.unblocked",
    "task.timeout",
    "task.lease_expired",
    "task.reassign_fallback",
    "task.waiting_approval",
    "plan.ready",
    "plan.created",
    "plan.assignment",
    "plan.cycle",
    "agent.waiting",
    "agent.none",
    "agent.matched",
    "agent.registered",
    "agent.deleted",
    "agent.master_changed",
    "worker.registered",
    "worker.removed",
    "project.retry_failed",
    "project.finished",
    "project.resumed",
    "project.paused",
    "project.created",
    "project.stalled",
    "project.failed",
    "system.error",
]

# 允许慢刷的累积型内容：一次来一批，立刻重绘反而闪。
MUST_BE_SLOW = [
    "memory.deleted",
    "report.bulk_deleted",
    "report.failed",
    "settings.updated",
    "mcp.added",
    "policy.updated",
]


def _slow_prefixes() -> list[str]:
    """从 app.js 里抠出 SLOW_EVENT_PREFIXES 的字面量。"""
    src = frontend_js()
    m = re.search(r"SLOW_EVENT_PREFIXES\s*=\s*\[(.*?)\]", src, re.S)
    if not m:
        raise AssertionError("app.js 里找不到 SLOW_EVENT_PREFIXES 定义")
    return re.findall(r'"([^"]+)"', m.group(1))


def _is_instant(event_type: str, prefixes: list[str]) -> bool:
    """app.js 里 isInstantEvent 的等价实现。"""
    return not any(event_type.startswith(p) for p in prefixes)


class TestInstantRefreshRouting(unittest.TestCase):
    def test_app_scripts_exist(self):
        """前端按域拆成 app-*.js：至少要有一片，且拼接后不为空。"""
        parts = sorted((Path(__file__).resolve().parent.parent / "frontend").glob("app-*.js"))
        self.assertTrue(parts, "找不到任何 app-*.js 分片")
        self.assertTrue(frontend_js().strip(), "分片拼接后为空，加载会白屏")

    def test_prefix_table_is_not_empty(self):
        self.assertTrue(_slow_prefixes(), "黑名单不能为空，否则所有事件都即时，会放大重绘")

    def test_dispatch_events_are_instant(self):
        """派发 / 领取 / 重排必须即时 —— 这就是「需要手动刷新」的原始抱怨。"""
        prefixes = _slow_prefixes()
        for ev in MUST_BE_INSTANT:
            with self.subTest(event=ev):
                self.assertTrue(_is_instant(ev, prefixes), f"{ev} 被归到慢刷通道了")

    def test_manual_retry_is_instant_even_if_not_listed(self):
        """白名单漏项的教训：新事件默认就该即时，不需要谁记得来加。"""
        prefixes = _slow_prefixes()
        self.assertTrue(_is_instant("task.brand_new_event", prefixes))
        self.assertTrue(_is_instant("agent.brand_new_event", prefixes))

    def test_content_events_stay_slow(self):
        prefixes = _slow_prefixes()
        for ev in MUST_BE_SLOW:
            with self.subTest(event=ev):
                self.assertFalse(_is_instant(ev, prefixes), f"{ev} 应该慢刷，避免整页反复重建")

    def test_no_whitelist_left_behind(self):
        """防回归：别再把白名单加回来。"""
        src = frontend_js()
        self.assertNotIn("INSTANT_EVENTS", src, "即时事件白名单已废弃，请改 SLOW_EVENT_PREFIXES")
        self.assertIn("refresh(isInstantEvent(data.type))", src, "SSE 回调必须按规则分流")

    def test_thinking_stream_does_not_trigger_refresh(self):
        """思考流直接贴面板，不能触发整页重绘（会打断滚动）。"""
        src = frontend_js()
        seg = src.split('data.type === "master.thinking"', 1)
        self.assertEqual(len(seg), 2, "找不到 master.thinking 分支")
        self.assertIn("return;", seg[1][:400], "思考流分支必须提前 return")


class TestRefreshPriority(unittest.TestCase):
    """刷新优先级只升不降。

    实测过：点「重排」后 SSE 在 4ms 就调了 refresh(true)，紧接着动作函数
    在 5ms 补了一次无参 refresh()，clearTimeout 把 60ms 换成 900ms ——
    界面 944ms 才动。所以 refresh 里必须有「慢不能顶掉急」的判断。
    """

    def setUp(self):
        self.src = frontend_js()

    def test_slow_cannot_demote_pending_instant(self):
        self.assertIn(
            'if (refreshPending === "instant" && !immediate) return;',
            self.src,
            "缺少降级保护：后来的 refresh() 会把已排的即时刷新顶成 900ms",
        )

    def test_pending_state_reset_when_timer_fires(self):
        """定时器跑起来必须清空 pending，否则后续刷新会被永久挡住。"""
        body = self.src.split("function refresh(immediate = false)", 1)[1]
        self.assertIn('refreshPending = null;', body[:400], "定时器回调开头要重置 pending")

    def test_user_actions_refresh_immediately(self):
        """用户点完按钮的刷新一律走即时通道。"""
        for fn in ("retryTask", "retryFailed", "relaunch", "cancelProject", "repDragEnd"):
            seg = self.src.split(f"function {fn}(", 1)
            self.assertEqual(len(seg), 2, f"找不到 {fn}")
            window = seg[1][:1200]
            self.assertIn(
                "refresh(true)",
                window,
                f"{fn} 里的 refresh() 没走即时通道，用户点完要等将近 1 秒",
            )



class TestBoardAutoRefresh(unittest.TestCase):
    """看板「下发 / 完成」自动跟上的兜底。

    即时路由（TestInstantRefreshRouting）只解决了「事件多快触发刷新」，
    但刷新本身走的是索引对齐的 morph —— 结构变化（新增任务、出现新 Agent
    分组、失败横幅出现）时索引会错位，表现就是「得手动刷新才显示」。
    这里锁住两道兜底：(1) 看板独立的轮询安全网；(2) 结构变化退回整块重渲染。
    """

    def setUp(self):
        self.src = frontend_js()

    def test_tasks_view_has_polling_safety_net(self):
        """看板必须有独立轮询兜底，不能像以前只靠 SSE（漏推就卡住）。"""
        self.assertIn(
            'STATE.route !== "tasks"',
            self.src,
            "缺少看板轮询守卫：任务视图没有独立的轮询安全网",
        )
        self.assertIn(", 3000);", self.src, "看板兜底轮询间隔没设成 3000ms")

    def test_structural_change_falls_back_to_full_render(self):
        """结构变化（节点集合 / 分组 / 失败横幅）必须退回整块重渲染，不走脆弱 morph。"""
        self.assertIn("function boardSig(", self.src, "缺少 boardSig 结构签名函数")
        self.assertIn("const structuralChange = boardSig(", self.src,
                      "renderTasks 没计算结构签名，无法判断是否结构变化")
        self.assertIn("&& !structuralChange", self.src,
                      "结构未变的条件没接到 morph 分支上")

    def test_morph_is_exception_safe(self):
        """morph 抛任何异常都不该让看板卡在旧状态 —— 必须退回整块重渲染。"""
        seg = self.src.split("morphChildren(view, tmp);", 1)
        self.assertEqual(len(seg), 2, "找不到 morphChildren(view, tmp) 调用")
        after = seg[1][:160]
        self.assertIn("catch", after, "morph 没有被 try/catch 包住，异常会静默卡死看板")
        self.assertIn("view.innerHTML = boardHtml;", after,
                      "morph 异常后没有退回整块重渲染兜底")


if __name__ == "__main__":
    unittest.main()
