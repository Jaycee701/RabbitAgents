"""演示用「拉取模式」Worker。零依赖，只用标准库。

它做的事：注册 → 定时心跳 → claim 任务 → 用本地 NativeRuntime 真执行 → 回报结果。
因为执行逻辑复用 backend.runtimes，所以远程 Worker 干出来的活跟平台内置执行器一致。

用法：
    python tools/demo_worker.py --url http://127.0.0.1:8000 --name worker-1
    python tools/demo_worker.py --url http://127.0.0.1:8000 --once          # 只领一个任务
    python tools/demo_worker.py --url http://127.0.0.1:8000 --caps port_scan,path_discover

注意：--once 模式下仍然需要 worker 自己先把任务领走；如果队列空就退出。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

DEFAULT_CAPS = [
    "recon", "http_probe", "header_audit", "port_scan", "path_discover",
    "analysis", "risk_assess", "report_writing", "text_summarize",
    "file_inventory", "code_review", "data_analysis", "reasoning", "mcp",
]


def http(method: str, url: str, body: dict | None = None, token: str = "", timeout: int = 60):
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=raw, method=method)
    if raw:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"{method} {url} -> HTTP {exc.code}: {detail}") from exc


def execute(task: dict, project: dict) -> dict:
    """复用平台内置执行器，保证远程与本地行为一致。"""
    from backend.runtimes import NativeRuntime

    payload = dict(task.get("payload") or {})
    if not payload.get("target") and project.get("targets"):
        payload["target"] = project["targets"][0]
    runtime = NativeRuntime()
    return runtime.execute({**task, "payload": payload}, {"kind": "native", "name": "remote"}, {"upstream": []})


def main() -> int:
    parser = argparse.ArgumentParser(description="RabbitAgents 拉取模式 Worker")
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="RabbitAgents 服务地址")
    parser.add_argument("--name", default="demo-worker-1")
    parser.add_argument("--caps", default="", help="逗号分隔的能力列表，留空则申请全部内置能力")
    parser.add_argument("--token", default="", help="开启鉴权后的 Bearer Token")
    parser.add_argument("--interval", type=float, default=1.5, help="轮询间隔（秒）")
    parser.add_argument("--once", action="store_true", help="只领一个任务就退出")
    args = parser.parse_args()

    base = args.url.rstrip("/")
    caps = [c.strip() for c in args.caps.split(",") if c.strip()] or list(DEFAULT_CAPS)

    worker = http("POST", base + "/api/workers",
                  {"name": args.name, "capabilities": caps, "max_concurrency": 2}, args.token)["worker"]
    worker_id = worker["id"]
    print(f"[worker] 已注册 {worker['name']} ({worker_id})，能力 {len(caps)} 项")

    done = 0
    last_beat = 0.0
    try:
        while True:
            now = time.time()
            if now - last_beat > 10:
                http("POST", f"{base}/api/workers/{worker_id}/heartbeat", {"inflight": 0}, args.token)
                last_beat = now

            job = http("POST", f"{base}/api/workers/{worker_id}/claim", {}, args.token).get("job")
            if not job:
                if args.once:
                    print("[worker] 队列为空，退出")
                    return 0
                time.sleep(args.interval)
                continue

            task = job["task"]
            print(f"[worker] 领取「{task['title']}」/ {task['capability']}")
            started = time.perf_counter()
            try:
                result = execute(task, job["project"])
            except Exception as exc:  # noqa: BLE001 - Worker 侧任何异常都要如实回报
                result = {"ok": False, "output": f"{type(exc).__name__}: {exc}", "data": {}}
            result.setdefault("latency_ms", int((time.perf_counter() - started) * 1000))

            outcome = http(
                "POST",
                f"{base}/api/workers/{worker_id}/report",
                {"task_id": task["id"], "execution_id": job["execution_id"], "result": result},
                args.token,
            )["outcome"]
            print(f"[worker] 回报：{outcome}")
            done += 1
            if args.once:
                return 0 if outcome.get("ok") else 1
    except KeyboardInterrupt:
        print(f"\n[worker] 手动停止，共处理 {done} 个任务")
        return 0
    finally:
        try:
            if not args.once:
                http("DELETE", f"{base}/api/workers/{worker_id}", None, args.token)
                print("[worker] 已注销")
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    sys.exit(main())
