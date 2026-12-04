"""DB 连接退出清理（2026-12-03）：atexit 关闭所有线程连接，不留 ResourceWarning。

背景：`db.conn()` 是 thread-local 长连接，以前从不明示 close，解释器收尾时
GC 会刷一堆 `ResourceWarning: unclosed database`。这里用子进程验证退出路径：
多开几个线程各拿一条连接，正常退出后 stderr 不该再有这个警告。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

CHILD = r"""
import threading
from backend import db

db.init_db()
db.q("SELECT 1")

def work():
    db.q("SELECT 1")

threads = [threading.Thread(target=work) for _ in range(3)]
for t in threads:
    t.start()
for t in threads:
    t.join()
print("db-exit-cleanup-ok")
"""


class TestDbExitCleanup(unittest.TestCase):
    def test_no_unclosed_database_warning_on_exit(self):
        env = dict(os.environ)
        env["RABBIT_DATA_DIR"] = tempfile.mkdtemp(prefix="rabbit_exit_")
        env["PYTHONWARNINGS"] = "always"
        env.pop("RABBIT_ALLOW_REAL_DATA", None)
        proc = subprocess.run(
            [sys.executable, "-c", CHILD],
            cwd=str(ROOT), env=env,
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(
            proc.returncode, 0,
            f"子进程异常退出\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
        )
        self.assertIn("db-exit-cleanup-ok", proc.stdout)
        self.assertNotIn(
            "unclosed database", proc.stdout + proc.stderr,
            f"退出时仍有未关闭连接：\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
        )


if __name__ == "__main__":
    unittest.main()
