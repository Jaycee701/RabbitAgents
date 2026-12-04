"""一次性抢救脚本（第二版）：从 SQLite 空闲页里捞回被 DELETE 掉的行。

背景：`python -m unittest discover -s tests` 用 `-s tests` 时，unittest 把
`tests` 目录当 top-level 导入 `test_xxx`，**不会执行 `tests/__init__.py`** ——
而那里才有把 RABBIT_DATA_DIR 指到临时目录的那行。于是整套测试跑在真实的
data/rabbit.db 上，每个用例 setUp 的 db.reset_all() 把业务表逐张清空。

做法：不依赖 sqlite 的 .recover（本机 sqlite3 是 Android 附带的老版本，没这命令），
直接按 b-tree 页格式扫全文件：逐页尝试解析成 table leaf，解 cell → record，
再按 schema 的列数 + **该表的 id 前缀**交叉校验，把能确认的行吐出来。
第一版只按列数校验，误报几千条（别的表的页被当成这张表解析）；
加 id 前缀后只剩真行。

只读模式（--dry）只统计；不带 --dry 才写库（写前请先复制一份库）。
"""
from __future__ import annotations

import re
import sqlite3
import struct
import sys
from pathlib import Path

MAX_PAGES = 400000
ISO = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")

# 表 → (id 列下标, 期望的 id 前缀列表)
RULES: dict[str, tuple[int, tuple[str, ...]]] = {
    "projects": (0, ("pj_",)),
    "tasks": (0, ("tk_",)),
    "executions": (0, ("ex_",)),
    "reports": (0, ("rp_",)),
    "agents": (0, ("ag_", "wk_")),
    "workers": (0, ("wk_",)),
    "memories": (0, ("mm_",)),
    "approvals": (0, ("ap_",)),
    "schedules": (0, ("sc_",)),
    "assets": (0, ("as_",)),
}


def varint(buf: bytes, i: int, end: int) -> tuple[int, int]:
    v = 0
    for k in range(9):
        if i >= end:
            raise ValueError("varint 越界")
        b = buf[i]
        i += 1
        if k == 8:
            return (v << 8) | b, i
        v = (v << 7) | (b & 0x7F)
        if not b & 0x80:
            return v, i
    raise ValueError("varint 过长")


def serial_len(t: int) -> int:
    if t in (0, 8, 9, 10, 11):
        return 0
    if t <= 4:
        return t
    if t == 5:
        return 6
    if t in (6, 7):
        return 8
    if t >= 12:
        return (t - 12) // 2 if t % 2 == 0 else (t - 13) // 2
    raise ValueError("未知 serial type")


def decode_record(payload: bytes, ncols: int) -> list | None:
    try:
        hlen, i = varint(payload, 0, len(payload))
    except ValueError:
        return None
    if hlen < 1 or hlen > len(payload):
        return None
    types: list[int] = []
    j = i
    while j < hlen:
        try:
            t, j = varint(payload, j, hlen)
        except ValueError:
            return None
        types.append(t)
    if len(types) != ncols:
        return None
    out: list = []
    p = hlen
    for t in types:
        n = serial_len(t)
        if p + n > len(payload):
            return None
        chunk = payload[p:p + n]
        p += n
        if t == 0:
            out.append(None)
        elif t >= 13 and t % 2 == 1:
            out.append(chunk.decode("utf-8", "replace"))
        elif t >= 12:
            out.append(chunk)
        elif t == 7:
            out.append(struct.unpack(">d", chunk)[0])
        elif t == 8:
            out.append(0)
        elif t == 9:
            out.append(1)
        else:
            out.append(int.from_bytes(chunk, "big", signed=True))
    return out


def scan(data: bytes, page_size: int, ncols: int, prefixes: tuple[str, ...]):
    total = len(data) // page_size
    for pno in range(1, min(total, MAX_PAGES) + 1):
        base = (pno - 1) * page_size
        page = data[base:base + page_size]
        if len(page) < page_size:
            break
        for hdr_off in ((100,) if pno == 1 else (0,)):
            if hdr_off + 8 > len(page):
                continue
            ncell = int.from_bytes(page[hdr_off + 3:hdr_off + 5], "big")
            if ncell == 0 or ncell * 2 + hdr_off + 8 > page_size:
                continue
            ptr_end = hdr_off + 8 + ncell * 2
            for c in range(ncell):
                off = int.from_bytes(page[hdr_off + 8 + c * 2: hdr_off + 10 + c * 2], "big")
                if off < ptr_end or off >= page_size:
                    continue
                try:
                    _plen, i = varint(page, off, page_size)
                    rowid, i = varint(page, i, page_size)
                except ValueError:
                    continue
                vals = decode_record(page[i:page_size], ncols)
                if vals is None:
                    continue
                key = vals[0]
                if isinstance(key, str) and any(key.startswith(p) for p in prefixes):
                    yield rowid, vals


def main(db_path: str, dry: bool) -> None:
    data = Path(db_path).read_bytes()
    con = sqlite3.connect(db_path)
    page_size = con.execute("PRAGMA page_size").fetchone()[0]
    existing = {t for (t,) in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    print(f"page_size={page_size} pages={len(data)//page_size}")
    for t, (id_idx, prefixes) in RULES.items():
        if t not in existing or id_idx != 0:
            continue
        cols = [r[1] for r in con.execute(f"PRAGMA table_info({t})")]
        rows: dict[str, list] = {}
        for _rowid, vals in scan(data, page_size, len(cols), prefixes):
            rows.setdefault(str(vals[0]), vals)
        print(f"{t:<12} recovered={len(rows)}")
        if dry or not rows:
            continue
        ph = ",".join("?" * len(cols))
        ok = 0
        for vals in rows.values():
            try:
                con.execute(f"INSERT OR IGNORE INTO {t}({','.join(cols)}) VALUES({ph})", vals)
                ok += 1
            except Exception:
                pass
        con.commit()
        print(f"    -> inserted {ok}")


if __name__ == "__main__":
    main(sys.argv[1], dry="--dry" in sys.argv)
