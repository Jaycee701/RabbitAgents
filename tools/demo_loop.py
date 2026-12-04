"""让演示项目一直处于"正在跑"的状态，方便反复观察画布动效。

为什么需要
==========
零成本演示项目的任务只用本地工具，跑完只要 4 秒。等你切到浏览器，早绿了。
而画布上真正显眼的动效（霓虹光环、扫光、游走光点）**只在 running 状态出现** ——
盯着一个全绿的项目找动效，当然什么都看不到。

这个脚本的做法：每隔几秒把任务重新排队一次，让画布始终有 running 的卡片。
它不造假状态 —— 每次都是真的重新执行（native 工具，零模型调用，不花钱）。

用法
====
    python tools/demo_loop.py            # 默认每 6 秒轮一次
    python tools/demo_loop.py --gap 3    # 加快节奏

Ctrl+C 停止。日志会显示每一轮重排了哪些任务。
"""
from __future__ import annotations

import argparse
import sys
import time

sys.path.insert(0, ".")

from backend import config, db  # noqa: E402


def _post(path: str) -> tuple[int, str]:
    """直接走 HTTP，跟浏览器点按钮是同一条路径（不绕过 api 层）。"""
    import urllib.request

    url = f"http://127.0.0.1:{config.PORT}{path}"
    req = urllib.request.Request(url, data=b"", method="POST")
    try:
        # 本机请求绝不能走环境代理：WorkBuddy 会往 HTTP_PROXY 里塞自己的代理，
        # 不加这个 opener 的话 127.0.0.1 也会被转走，直接 502。
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=10) as resp:
            return resp.status, resp.read(200).decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        return 0, f"{type(exc).__name__}: {exc}"


def main() -> int:
    ap = argparse.ArgumentParser(description="让演示项目持续运行，便于观察动效")
    ap.add_argument("--gap", type=float, default=6.0, help="每轮间隔秒数（默认 6）")
    ap.add_argument("--batch", type=int, default=1, help="每轮重排的任务数（默认 1；复杂项目可给 3）")
    ap.add_argument("--project", default="", help="项目 id，默认取最新的『动效演示』")
    args = ap.parse_args()

    db.init_db()
    pid = args.project.strip()
    if not pid:
        row = db.q1("SELECT id FROM projects WHERE name LIKE '动效演示%' ORDER BY created_at DESC LIMIT 1")
        if not row:
            print("找不到演示项目。先跑一次: python tools/make_free_demo.py")
            return 1
        pid = row["id"]

    print(f"项目 {pid} · 每 {args.gap}s 重排 {args.batch} 个 · Ctrl+C 停止")
    print(f"打开: http://127.0.0.1:{config.PORT}/#/tasks")
    print()

    round_no = 0
    try:
        while True:
            round_no += 1
            tasks = db.q(
                "SELECT id, title, status FROM tasks WHERE project_id=? ORDER BY created_at",
                (pid,),
            )
            # 只重排「终态或卡死」的任务（Completed / Failed / Cancelled）：
            # - 绝不碰 Ready / Running：这两类交给调度器跑，循环去 retry 一个
            #   「正要跑/刚在跑」的任务会把在途执行打断成 Cancelled（演示里出现过的
            #   斜杠取消闪烁）；
            # - Failed / Cancelled 纳入，让演示能自我修复：上一轮若因竞态被打断成
            #   Cancelled，这一轮会被重新排队、跑完变绿，不会永久卡在取消态。
            # 叠加「当前有在途执行则跳过」的双保险，彻底消除打断成 Cancelled 的竞态。
            running_ids = {e["task_id"] for e in
                           db.q("SELECT task_id FROM executions WHERE status='Running'")}
            runnable = [t for t in tasks
                        if t["status"] in ("Completed", "Failed", "Cancelled")
                        and t["id"] not in running_ids]
            done = []
            if runnable and args.batch > 0:
                # 轮次错位取一段，保证所有任务都能轮到，且每轮分散在不同位置
                start = (round_no * args.batch) % len(runnable)
                picks = [runnable[(start + k) % len(runnable)] for k in range(min(args.batch, len(runnable)))]
                for t in picks:
                    code, _ = _post(f"/api/tasks/{t['id']}/retry")
                    if code == 200:
                        done.append(t["title"])
            print(f"[第 {round_no} 轮] 重排 {len(done)} 个: {'、'.join(done) if done else '(无)'}")
            time.sleep(max(1.0, args.gap))
    except KeyboardInterrupt:
        print("\n停止。项目会自己跑完最后一轮，稍等几秒就会全部变绿。")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
