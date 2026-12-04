"""schema 版本化迁移（2026-12-03 优化）：user_version 锚点 + 老库增量升级。

覆盖：
- 老库（缺 idem 列、user_version=1）升级 → 补列、版本推进到 SCHEMA_VERSION；
- 重复 init_db 幂等（版本不再回退、列不重复加）；
- 新库直接落在当前版本；
- 库版本高于代码（降级场景）→ 警告而不是静默半残。
"""
from __future__ import annotations

import io
import sqlite3
import unittest
from contextlib import redirect_stdout

from backend import db


class TestSchemaMigration(unittest.TestCase):
    def test_old_db_upgrades_columns_and_version(self):
        db.init_db()
        c = db.conn()
        # 模拟老库：先删依赖 idem 的唯一索引，再抹列（SQLite DROP COLUMN
        # 会把依赖该列的索引一起带走，直接删会报索引错误）
        c.execute("DROP INDEX IF EXISTS idx_events_idem")
        c.execute("ALTER TABLE events DROP COLUMN idem")
        c.execute("PRAGMA user_version = 1")
        c.commit()
        # tasks 的 v2 列也抹掉一个，验证多表批量补列
        c.execute("ALTER TABLE tasks DROP COLUMN blocked_reason")
        c.commit()

        db.init_db()
        c = db.conn()
        cols = {row[1] for row in c.execute("PRAGMA table_info(events)").fetchall()}
        self.assertIn("idem", cols, "老库升级后 idem 列应被补回")
        task_cols = {row[1] for row in c.execute("PRAGMA table_info(tasks)").fetchall()}
        self.assertIn("blocked_reason", task_cols, "老库升级后 blocked_reason 应被补回")
        ver = int(c.execute("PRAGMA user_version").fetchone()[0])
        self.assertEqual(ver, db.SCHEMA_VERSION, "升级后版本应推进到 SCHEMA_VERSION")

    def test_repeated_init_is_idempotent(self):
        db.init_db()
        first = int(db.conn().execute("PRAGMA user_version").fetchone()[0])
        db.init_db()
        db.init_db()
        ver = int(db.conn().execute("PRAGMA user_version").fetchone()[0])
        self.assertEqual(ver, first)
        # 重复 init 不该把已补的列再加一遍（PRAGMA table_info 应只有一列 idem）
        cols = [row[1] for row in db.conn().execute("PRAGMA table_info(events)").fetchall()]
        self.assertEqual(cols.count("idem"), 1)

    def test_fresh_db_starts_at_current_version(self):
        db.reset_all()
        db.init_db()
        ver = int(db.conn().execute("PRAGMA user_version").fetchone()[0])
        self.assertEqual(ver, db.SCHEMA_VERSION)

    def test_downgrade_warns_instead_of_silent(self):
        db.init_db()
        db.conn().execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 5}")
        db.conn().commit()
        buf = io.StringIO()
        with redirect_stdout(buf):
            db.init_db()
        self.assertIn("高于当前代码", buf.getvalue(), "降级场景必须显式警告")
        # 复原版本号，避免污染同模块后面的用例（它们假设库在当前版本）
        db.conn().execute(f"PRAGMA user_version = {db.SCHEMA_VERSION}")
        db.conn().commit()


if __name__ == "__main__":
    unittest.main()
