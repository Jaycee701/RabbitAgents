#!/usr/bin/env python3
"""扫描本机已安装的 Agent CLI，按实况重建 bridges.json。

用法
----
    python tools/discover_agents.py            # 探测 + 写入（会先打印计划）
    python tools/discover_agents.py --dry-run  # 只探测，不写文件

分发给别人后的第一步：装好自己要用的 CLI（dsh / claude / pi / codex /
gemini / workbuddy），跑一次这个脚本，再双击「start-launcher.bat」。
不装、不下载、不执行任何被发现的 CLI —— 只找可执行文件在哪。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import discovery  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="按本机已装 Agent 重建 bridges.json")
    ap.add_argument("--dry-run", action="store_true", help="只探测并打印计划，不写文件")
    ap.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    args = ap.parse_args()

    result = discovery.rebuild_bridges(apply=not args.dry_run)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    print("本机 Agent 发现结果")
    print("=" * 58)
    for p, item in result["detected"].items():
        tag = "已配置路径" if item["source"] == "configured" else "系统 PATH / 安装位置"
        print(f"  [OK] {item['name']:<20} {item['path']}  ({tag})")
    for p, item in result["skipped"].items():
        print(f"  [ -- ] {item['name']:<20} 未安装 / 找不到 {item['cli']} 命令")
    print("-" * 58)
    print(f"  发现 {len(result['detected'])} 个，跳过 {len(result['skipped'])} 个，"
          f"去掉重复终端 {result['removed_duplicates']} 个")
    if result["detected"]:
        names = ", ".join(i["name"] for i in result["detected"].values())
        print(f"  可用终端：{names}")
    if args.dry_run:
        print("  [--dry-run] 未写文件。去掉 --dry-run 才会重建 bridges.json。")
    else:
        print(f"  已写入 {result['path']}")
        print("  下一步：双击「start-launcher.bat」启动平台与桥；"
              "面板显示的在线数按 Worker 心跳判定，不再是进程数。")
    return 0 if result["detected"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
