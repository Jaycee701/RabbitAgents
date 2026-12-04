"""停止脚本的端口监听解析回归。

真实踩过：旧正则要求本地和外部地址都以 :8000 结尾，而 LISTENING 行的
外部地址永远是 0.0.0.0:0 / [::]:0 —— 一个 PID 都匹配不到，脚本谎报
「平台没在跑」，反复启动就堆出多个实例抢同一端口。
"""
from __future__ import annotations

import unittest

from tools.stop_all import _listening_pids

SAMPLE = """\
活动连接

  协议  本地地址          外部地址        状态           PID
  TCP    127.0.0.1:8000         0.0.0.0:0              LISTENING       15692
  TCP    127.0.0.1:8000         0.0.0.0:0              LISTENING       11804
  TCP    127.0.0.1:8000         127.0.0.1:2214         ESTABLISHED     15692
  TCP    127.0.0.1:8123         0.0.0.0:0              LISTENING       9999
  TCP    [::]:8000              [::]:0                 LISTENING       23572
"""


class TestListeningPids(unittest.TestCase):
    def test_real_listening_lines_are_matched(self):
        self.assertEqual(_listening_pids(SAMPLE, 8000), {15692, 11804, 23572})

    def test_established_and_other_ports_excluded(self):
        pids = _listening_pids(SAMPLE, 8000)
        self.assertNotIn(9999, pids)
        self.assertEqual(_listening_pids(SAMPLE, 8123), {9999})

    def test_case_insensitive_and_empty(self):
        self.assertEqual(_listening_pids("  tcp    0.0.0.0:8000   0.0.0.0:0   listening   42", 8000), {42})
        self.assertEqual(_listening_pids("", 8000), set())
        self.assertEqual(_listening_pids("nothing here", 8000), set())


if __name__ == "__main__":
    unittest.main()
