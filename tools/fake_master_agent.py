"""假的主 Agent（http 型）：收到规划请求 → 返回一份带 assign_to 的 JSON 计划。

用途：验证「拆解与分派归主 Agent」这条链路 —— 平台是否把属下列表发了过去、
是否按主 Agent 给的标题落库、是否尊重它写的 assign_to。
"""
import json
import os
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SEEN = os.path.join(tempfile.gettempdir(), "fake_master_seen.json")

REPLY = """```json
{
  "summary": "分三路：摸现状、找证据、给结论",
  "steps": [
    {"key": "s1", "title": "摸清当前实现", "capability": "analysis",
     "objective": "梳理现有实现", "assign_to": "执行小工",
     "deliverable": "现状清单", "acceptance": "列出关键文件与职责"},
    {"key": "s2", "title": "补充证据", "capability": "analysis",
     "objective": "补齐可复核依据", "assign_to": "执行小工",
     "depends_on": ["s1"], "deliverable": "证据片段", "acceptance": "每条结论有出处"},
    {"key": "s3", "title": "汇总结论", "capability": "report_writing",
     "objective": "合并两路产出", "assign_to": "",
     "depends_on": ["s1", "s2"], "deliverable": "总结报告", "acceptance": "结论完整且指出缺口"}
  ]
}
```"""


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8", "replace") if n else "{}"
        try:
            body = json.loads(raw or "{}")
        except ValueError:
            body = {"_raw": raw[:2000]}
        try:
            with open(SEEN, "w", encoding="utf-8") as f:
                json.dump(body, f, ensure_ascii=False, indent=2)
        except OSError:
            pass

        # 同一个假 Agent 既当主 Agent 也当下属，得按任务性质分别回话：
        # 规划请求要 JSON 计划，执行请求要实质内容（否则审查会判「只有占位输出」）。
        text = json.dumps(body, ensure_ascii=False)
        is_plan = "可指派的下属" in text or "只输出一个 JSON 对象" in text
        if is_plan:
            reply = REPLY
        else:
            title = ""
            try:
                title = (body.get("task") or {}).get("title") or "任务"
            except Exception:  # noqa: BLE001
                pass
            reply = (
                f"## {title} · 结论\n\n"
                "经检查，相关实现集中在三处：\n\n"
                "1. `backend/master/core.py` —— 规划入口，主 Agent 出计划；\n"
                "2. `backend/master/router.py` —— 按评分选执行者；\n"
                "3. `backend/workers.py` —— 拉取型 Worker 的原子抢占。\n\n"
                "以上路径均已实际读取文件确认，关键函数：`plan_project` / `route` / `claim`。\n"
            )

        out = json.dumps({"ok": True, "output": reply}, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args):
        return


if __name__ == "__main__":
    port = int(os.environ.get("FAKE_MASTER_PORT", "8018"))
    print(f"fake master on {port}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
