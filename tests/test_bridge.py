"""外部 Agent 桥的单元测试。

这一层不启动任何外部 CLI：只钉住「载荷 → 提示词 → argv → 解析」这几段纯逻辑。
真正调 dsh / codebuddy 的端到端验证放在 test_api.py 里用 echo provider 跑，
这样外部依赖（登录态、凭据文件）坏了也不会把这一层测试拖红。
"""
from __future__ import annotations

import json
import os
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

from tools import bridge_agent as ba

JOB = {
    "execution_id": "ex_test",
    "project": {"id": "pj_1", "name": "桥接测试", "goal": "总结仓库用途", "targets": ["http://127.0.0.1:8000"]},
    "task": {
        "id": "tk_1",
        "title": "外部 Agent 执行",
        "description": "读取 README 并给出一句结论",
        "capability": "agent_task",
        "risk": "passive",
        "payload": {"hint": "只读"},
    },
}

DSH_EXE = r"C:\fake\DeepSeek Harness.exe"
DSH_CLI = r"C:\fake\resources\app.asar\dsh\node_modules\@deepseek-ai\dsh-desktop-host\lib\cli.js"


def argv_args(**kw) -> SimpleNamespace:
    base = dict(
        dsh_profile="headless", cb_bin="", cb_port=29978, cb_tools="",
        # dsh 默认按 path 模式测：桌面运行时是否安装因机器而异，测试不能依赖它
        dsh_mode="path", dsh_bin="dsh", dsh_exe="", dsh_cli_js="", dsh_json="",
        dsh_permission="",
        # 显式给一个不存在的工作目录：避免读到仓库根真实 .env 里的 key 让用例失去确定性
        cwd=Path(r"C:\no-such-rabbit-workdir"),
    )
    base.update(kw)
    return SimpleNamespace(**base)


class TestPrompt(unittest.TestCase):
    def test_description_goes_into_body_not_title(self):
        """任务标题是平台侧的短标签（「外部 Agent 执行」），真正要做什么必须在正文里。"""
        prompt = ba.build_prompt(JOB)["text"]
        self.assertIn("要做的事：", prompt)
        self.assertIn("读取 README 并给出一句结论", prompt)
        self.assertIn("项目目标：总结仓库用途", prompt)
        self.assertIn("授权范围：http://127.0.0.1:8000", prompt)
        self.assertIn("附加参数：", prompt)

    def test_missing_targets_means_readonly(self):
        job = {**JOB, "project": {**JOB["project"], "targets": []}}
        self.assertIn("未声明（按只读处理）", ba.build_prompt(job)["text"])

    def test_missing_description_falls_back_to_title(self):
        job = {**JOB, "task": {**JOB["task"], "description": ""}}
        self.assertIn("外部 Agent 执行", ba.build_prompt(job)["text"])

    def test_single_task_has_no_lane_block(self):
        """没有 lane 标记的（老的单路任务）不该出现分工说明，
        否则会平白告诉 Agent 「你是唯一执行者」而其实还有别的路。"""
        info = ba.build_prompt(JOB)
        self.assertIsNone(info["lane"])
        self.assertNotIn("你的分工", info["text"])

    def test_lane_block_tells_agent_its_role_and_peers(self):
        """多路并行时，每个 Agent 必须知道：自己是第几路、负责什么、旁边还有谁。
        否则几个 Agent 会交出几乎一样的内容 —— 那是假并行。"""
        job = {
            **JOB,
            "task": {
                **JOB["task"],
                "payload": {
                    "lane": 2,
                    "lane_key": "review",
                    "lane_label": "独立复核",
                    "role": "独立路径复核，重点找遗漏",
                    "peers": "dispatch1（全面执行）",
                    "deliverable": "复核结论",
                },
            },
        }
        info = ba.build_prompt(job)
        text = info["text"]
        self.assertEqual(info["lane"], 2)
        self.assertIn("你的分工", text)
        self.assertIn("第 2 路", text)
        self.assertIn("独立复核", text)
        self.assertIn("dispatch1（全面执行）", text)
        self.assertIn("复核结论", text)

    def test_lane_block_does_not_leak_peer_payload(self):
        """peers 只是给人看的同伴说明，不该原样出现在附加参数 JSON 里
        （那是平台内部的调度信息，对 Agent 是噪音）。"""
        job = {
            **JOB,
            "task": {**JOB["task"], "payload": {"lane": 1, "peers": "dispatch2（独立复核）"}},
        }
        text = ba.build_prompt(job)["text"]
        self.assertNotIn('"peers"', text)


class TestCliFailureDetection(unittest.TestCase):
    """识别「假成功」：外部 CLI 出认证/额度问题时退出码仍是 0。

    这是实测踩到的坑：WorkBuddy 未登录时，stdout 里只有一句
    "Authentication required. Please use /login"，退出码 0。
    桥早期直接当成功上报，平台于是显示 Completed、产出是一句错误提示 ——
    用户以为活干完了，实际什么都没做。
    """

    def test_authentication_required_is_failure(self):
        out = ("mods: loaded mod \"subscription-gate\"\n"
               "Authentication required. Please use /login command to sign in to your account")
        hit = ba.detect_cli_failure(out, "", out)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["kind"], "auth")
        self.assertIn("/login", hit["message"])
        self.assertNotIn(".bat", hit["message"],
                         "登录指引不能指向已删除的 bat 文件")

    def test_insufficient_balance_is_failure(self):
        out = 'dsh: QUOTA: Insufficient Balance (request_id: abc-123)'
        hit = ba.detect_cli_failure(out, "", out)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["kind"], "quota")
        self.assertIn("top_up", hit["message"])

    def test_transport_failure_points_at_baseurl(self):
        """TRANSPORT 通常是 baseURL 指向了不存在的桥，得给出这个方向。"""
        out = 'dsh: TRANSPORT: DeepSeek Messages transport failed'
        hit = ba.detect_cli_failure(out, "", out)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["kind"], "transport")
        self.assertIn("baseURL", hit["message"])

    def test_normal_output_is_not_failure(self):
        """正常产出里出现「登录」之类的词不该误判 —— 只看错误特征串。"""
        out = "## 结论\n这个项目是一个多 Agent 协作平台，包含登录模块与任务调度。"
        self.assertIsNone(ba.detect_cli_failure(out, "", out))

    def test_empty_output_is_not_failure(self):
        """空输出交给上层判「没有返回内容」，不在这一层制造假失败。"""
        self.assertIsNone(ba.detect_cli_failure("", "", ""))

    def test_quota_does_not_suggest_setting_api_key(self):
        """余额不足时不能提示「请设置 DEEPSEEK_API_KEY」—— key 本身是好的。

        实测坑：判断顺序反了（先看退出码、后判错误特征），
        QUOTA 会走进退出码分支，拿到一段「headless 不读 GUI 登录态」的提示，
        把用户往错误的方向引 —— 真因只是账户没钱了。
        """
        from unittest import mock

        class _Proc:
            returncode = 1
            stdout = ""
            stderr = "dsh: QUOTA: Insufficient Balance (request_id: x)"

        args = mock.Mock()
        args.max_output = 2000
        args.timeout = 30
        args.idle_timeout = 0
        args.session_mode = "off"
        args.heartbeat = 0
        args.dsh_mode = "desktop"
        args.dsh_exe = ""
        args.dsh_cli_js = ""
        args.dsh_bin = ""
        args.dsh_profile = "headless"
        args.dsh_json = ""
        args.dsh_permission = ""
        args.cwd = ""

        # 静默判死重构后，子进程交互收敛到 _spawn_collect：mock 它即可，
        # 返回 (stdout, stderr, returncode, timeout_kind)。
        with mock.patch.object(ba, "_spawn_collect",
                               return_value=("", _Proc.stderr, _Proc.returncode, "")):
            result = ba.run_job(
                {"task": {"id": "t", "title": "汇总", "description": "d"},
                 "project": {"id": "p", "name": "n", "goal": "g", "targets": []}},
                "dsh", args,
            )
        self.assertFalse(result["ok"])
        self.assertIn("充值", result["output"])
        self.assertNotIn("DEEPSEEK_API_KEY", result["output"],
                         "余额不足时不该让人去设置 key")


class TestParseOutput(unittest.TestCase):
    def test_codebuddy_json_result(self):
        body, meta = ba.parse_output("codebuddy", 'noise line\n{"result":"做完了","session_id":"s1","num_turns":2}')
        self.assertEqual(body, "做完了")
        self.assertEqual(meta["session_id"], "s1")
        self.assertEqual(meta["num_turns"], 2)

    def test_codebuddy_bad_json_falls_back_to_raw(self):
        body, meta = ba.parse_output("codebuddy", "登录已过期")
        self.assertEqual(body, "登录已过期")
        self.assertEqual(meta, {})

    def test_dsh_plain_text_trimmed(self):
        body, meta = ba.parse_output("dsh", "  bridge-ok  \n")
        self.assertEqual(body, "bridge-ok")
        self.assertEqual(meta, {})

    def test_dsh_event_stream_uses_final_text(self):
        stdout = "\n".join([
            json.dumps({"type": "session", "sessionId": "session-abc", "cwd": "D:/repo"}),
            json.dumps({"type": "status", "phase": "turn_start", "turn": 1}),
            json.dumps({"type": "tool_call", "callId": "c1", "tool": "pwsh", "input": {}}),
            json.dumps({"type": "text", "text": "中间过程"}),
            json.dumps({"type": "status", "phase": "turn_end", "turn": 1, "reason": "completed"}),
            json.dumps({"type": "final", "text": "最终结论"}),
        ])
        body, meta = ba.parse_output("dsh", stdout, json_mode=True)
        self.assertEqual(body, "最终结论")
        self.assertEqual(meta["session_id"], "session-abc")
        self.assertEqual(meta["turn_reason"], "completed")
        self.assertEqual(meta["tool_calls"], 1)
        self.assertEqual(meta["events"], 6)

    def test_dsh_event_stream_falls_back_to_text_blocks(self):
        """turn 内失败时 final 可能是空的，正文要退回已提交的 text 块。"""
        stdout = "\n".join([
            json.dumps({"type": "session", "sessionId": "session-x"}),
            json.dumps({"type": "text", "text": "半截结论"}),
        ])
        body, meta = ba.parse_output("dsh", stdout, json_mode=True)
        self.assertEqual(body, "半截结论")
        self.assertEqual(meta["session_id"], "session-x")

    def test_dsh_json_flag_without_events_falls_back_to_raw(self):
        """老 CLI 不认 --json 时只会打错误文本，不能把输出吞成空字符串。"""
        body, meta = ba.parse_output("dsh", "error: unknown option '--json'", json_mode=True)
        self.assertIn("unknown option", body)
        self.assertEqual(meta, {})


class TestArgv(unittest.TestCase):
    def test_dsh_path_mode_no_longer_hardcodes_cmd_c(self):
        """PATH 模式不再硬编码 cmd /c：改走 cli_argv（能拆就 node/exe 直调，拆不开才回落）。

        2026-11-10：cmd.exe 命令行上限只有 8191，长提示词经它转发直接抛
        "The command line is too long."。真实运行时 shutil.which("dsh") 拿到的是
        dsh.CMD，cli_argv 会拆成 node 入口直调，上限提到 CreateProcess 32767。
        """
        argv = ba.provider_argv("dsh", "做点事", argv_args())
        self.assertNotEqual(argv[0], "cmd", "PATH 模式不该再硬编码 cmd /c")
        self.assertIn("--profile", argv)
        self.assertIn("headless", argv)
        self.assertEqual(argv[-1], "做点事")
        self.assertNotIn("--json", argv)

    def test_dsh_desktop_mode_uses_electron_runtime_and_json(self):
        argv = ba.provider_argv("dsh", "做点事", argv_args(dsh_mode="desktop", dsh_exe=DSH_EXE, dsh_cli_js=DSH_CLI))
        self.assertEqual(argv[0], DSH_EXE)
        self.assertIn("--expose-internals", argv)
        self.assertEqual(argv[2], DSH_CLI)
        self.assertIn("--json", argv)
        # 桌面版走 stdin，命令行里不该出现任务正文
        self.assertNotIn("做点事", argv)

    def test_dsh_prompt_channel_follows_runtime(self):
        self.assertEqual(ba.dsh_invocation(argv_args())["prompt_via"], "argv")
        desktop = ba.dsh_invocation(argv_args(dsh_mode="desktop", dsh_exe=DSH_EXE, dsh_cli_js=DSH_CLI))
        self.assertEqual(desktop["prompt_via"], "stdin")

    def test_dsh_desktop_invocation_sets_electron_env(self):
        inv = ba.dsh_invocation(argv_args(dsh_mode="desktop", dsh_exe=DSH_EXE, dsh_cli_js=DSH_CLI))
        self.assertEqual(inv["runtime"], "desktop")
        self.assertTrue(inv["json"])
        self.assertEqual(inv["env"]["ELECTRON_RUN_AS_NODE"], "1")

    def test_dsh_path_mode_defaults_to_plain_text(self):
        inv = ba.dsh_invocation(argv_args())
        self.assertEqual(inv["runtime"], "path")
        self.assertFalse(inv["json"])

    def test_desktop_detected_through_asar_archive(self):
        """cli.js 在 app.asar 里，Python 的 is_file() 看不到它；只能靠 app.asar 认安装目录。"""
        from pathlib import Path
        from unittest import mock

        exe = Path(r"C:\fake\DeepSeek Harness.exe")
        archive = exe.parent / "resources" / "app.asar"
        real = {str(exe), str(archive)}

        def fake_is_file(self):
            return str(self) in real

        with mock.patch.object(Path, "is_file", fake_is_file):
            pair = ba.dsh_desktop_pair(str(exe))
        self.assertIsNotNone(pair)
        self.assertEqual(pair[0], str(exe))
        self.assertTrue(pair[1].endswith("cli.js"))

    def test_auto_falls_back_to_path_without_api_key(self):
        """桌面 headless 不读 GUI 登录态：没 key 就退回老 CLI，别把能跑的路挤掉。

        注：网页版免费桥通道已下线，现在只有「没 key」这一个退回条件。
        """
        from unittest import mock

        fake = (r"C:\fake\DeepSeek Harness.exe", r"C:\fake\cli.js")
        env = {k: v for k, v in os.environ.items() if k not in ("DEEPSEEK_API_KEY", "DSH_HOME")}
        env["DSH_HOME"] = r"C:\no-such-dsh-home"
        with mock.patch.object(ba, "dsh_desktop_pair", return_value=fake), \
                mock.patch.dict(os.environ, env, clear=True):
            inv = ba.dsh_invocation(argv_args(dsh_mode="auto"))
        self.assertEqual(inv["runtime"], "path")
        self.assertFalse(inv["json"])
        self.assertIn("DEEPSEEK_API_KEY", inv["reason"])

    def test_auto_uses_desktop_when_api_key_present(self):
        from unittest import mock

        fake = (r"C:\fake\DeepSeek Harness.exe", r"C:\fake\cli.js")
        # 隔离真实的 ~/.dsh：本机配置里可能指向免费桥，会改变 reason 文案。
        # DEEPSEEK_API_KEY 必须保留（clear=True 会把它一起清掉）。
        env = {k: v for k, v in os.environ.items() if k != "DSH_HOME"}
        env["DSH_HOME"] = r"C:\no-such-dsh-home"
        env["DEEPSEEK_API_KEY"] = "sk-test"
        with mock.patch.object(ba, "dsh_desktop_pair", return_value=fake), \
                mock.patch.dict(os.environ, env, clear=True):
            inv = ba.dsh_invocation(argv_args(dsh_mode="auto"))
        self.assertEqual(inv["runtime"], "desktop")
        self.assertTrue(inv["json"])
        self.assertIn("环境变量", inv["reason"])

    def test_dotenv_key_detection(self):
        """headless 也会读 <cwd>/.env，自动模式必须认它，否则会误退回会崩的老 CLI。"""
        from unittest import mock

        with mock.patch.object(Path, "read_text", lambda self, **kw: "DEEPSEEK_API_KEY=sk-x\n"):
            self.assertTrue(ba._dotenv_has_key(Path(r"C:\any\.env")))
        with mock.patch.object(Path, "read_text", lambda self, **kw: "# DEEPSEEK_API_KEY=\n"):
            self.assertFalse(ba._dotenv_has_key(Path(r"C:\any\.env")))

    def test_auto_uses_desktop_when_dotenv_has_key(self):
        from unittest import mock

        fake = (r"C:\fake\DeepSeek Harness.exe", r"C:\fake\cli.js")
        env = {k: v for k, v in os.environ.items() if k not in ("DEEPSEEK_API_KEY", "DSH_HOME")}
        env["DSH_HOME"] = r"C:\no-such-dsh-home"
        with mock.patch.object(ba, "dsh_desktop_pair", return_value=fake), \
                mock.patch.object(Path, "read_text", lambda self, **kw: "DEEPSEEK_API_KEY=sk-x\n"), \
                mock.patch.dict(os.environ, env, clear=True):
            inv = ba.dsh_invocation(argv_args(dsh_mode="auto", cwd=Path(r"C:\proj")))
        self.assertEqual(inv["runtime"], "desktop")
        self.assertIn("key 来自", inv["reason"])

    def test_dsh_permission_env_is_passed(self):
        inv = ba.dsh_invocation(argv_args(dsh_permission="danger-full-access"))
        self.assertEqual(inv["env"]["DSH_PERMISSION_MODE"], "danger-full-access")

    def test_dsh_json_can_be_forced(self):
        argv = ba.provider_argv("dsh", "x", argv_args(dsh_json="on"))
        self.assertIn("--json", argv)

    def test_codebuddy_disables_tools_by_default(self):
        argv = ba.provider_argv("codebuddy", "做点事", argv_args())
        self.assertIn("--output-format", argv)
        self.assertIn("json", argv)
        # --tools "" 表示全部禁用：外部 Agent 的工具调用不经过平台策略层，默认最小权限
        idx = argv.index("--tools")
        self.assertEqual(argv[idx + 1], "")

    def test_codebuddy_port_is_configurable(self):
        argv = ba.provider_argv("codebuddy", "x", argv_args(cb_port=29979))
        self.assertEqual(argv[argv.index("--port") + 1], "29979")

    def test_unknown_provider_raises(self):
        with self.assertRaises(ValueError):
            ba.provider_argv("nope", "x", argv_args())


class TestCleanEnv(unittest.TestCase):
    def test_proxy_vars_are_stripped(self):
        """实测坑：WorkBuddy 把 29994 写进 HTTP(S)_PROXY，codebuddy CLI 在 setProxy 处直接崩。"""
        os.environ["HTTP_PROXY"] = "http://127.0.0.1:29994"
        os.environ["HTTPS_PROXY"] = "http://127.0.0.1:29994"
        try:
            env = ba.clean_env()
            self.assertNotIn("HTTP_PROXY", env)
            self.assertNotIn("HTTPS_PROXY", env)
            self.assertIn("127.0.0.1", env["NO_PROXY"])
        finally:
            os.environ.pop("HTTP_PROXY", None)
            os.environ.pop("HTTPS_PROXY", None)

    def test_lite_bundle_var_is_injected(self):
        """实测坑：桌面版打包只留 lite 产物（dist 没有 codebuddy.js），
        codebuddy 入口靠这个变量走 codebuddy-lite-wb.mjs，否则 MODULE_NOT_FOUND。
        桥给子进程注入它，用户不用手动 export。"""
        os.environ.pop("CODEBUDDY_FORCE_LITE_WB_BUNDLE", None)
        try:
            env = ba.clean_env()
            self.assertEqual(env.get("CODEBUDDY_FORCE_LITE_WB_BUNDLE"), "1")
        finally:
            os.environ.pop("CODEBUDDY_FORCE_LITE_WB_BUNDLE", None)

    def test_api_bypasses_system_proxy(self):
        """实测坑：WorkBuddy 把 HTTP_PROXY=http://127.0.0.1:13198 写进环境变量，
        而 urllib 默认读环境 proxy —— 连「访问本机 127.0.0.1:8000」都会被塞进代理，
        代理进程不在时报 HTTP 502 upstream connect failed，看起来像「后端没起来」。
        clean_env 只清子进程环境，桥自己发的请求同样中招，所以 api() 必须显式
        装一个空 ProxyHandler。

        断言方式：起一个本地 HTTP 服务，把环境里的代理全指向死端口 9，
        然后用**生产用的 opener** 直连它 —— 能拿到响应才说明真的绕过了代理。
        """
        import http.server
        import threading

        # 起一个本地 HTTP 服务，任何经过代理的请求都拿不到它
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                body = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):  # 静音
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        # 把所有代理环境变量指向一个死端口：走代理必然失败
        saved = {}
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
                    "ALL_PROXY", "all_proxy"):
            saved[key] = os.environ.get(key)
            os.environ[key] = "http://127.0.0.1:9"  # discard 端口，必连不上
        # NO_PROXY 也必须清：WorkBuddy 环境预设了 NO_PROXY=127.0.0.1,localhost，
        # urllib 对目标 IP 命中 no_proxy 时会绕过代理直连 —— 对照组就不会失败，
        # 这条用例在那种环境下 100% 假失败（实测 2026-11-25）。
        for key in ("NO_PROXY", "no_proxy"):
            saved[key] = os.environ.get(key)
            os.environ.pop(key, None)
        try:
            # 生产用的 opener 必须能直连（ProxyHandler({}) 在构造时就把代理表定死为空，
            # 与环境变量无关，所以模块导入时建好也一直有效）
            with ba._OPENER.open(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
                self.assertEqual(resp.read().decode("utf-8"), '{"ok": true}')

            # 对照组：默认 opener 在同样环境下必须失败
            # （否则说明环境代理压根没生效，这测试就测不出东西）
            default_opener = urllib.request.build_opener()
            with self.assertRaises(urllib.error.URLError):
                default_opener.open(f"http://127.0.0.1:{port}/health", timeout=5)
        finally:
            for key, val in saved.items():
                if val is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = val
            srv.shutdown()


class TestCapabilityName(unittest.TestCase):
    def test_capability_is_bridge_contract(self):
        """`agent_task` 现在只是执行通道标记，不是能力分类。

        平台没有可推送的 CLI 端点，这类任务只能由拉取型 Worker 主动 claim；
        桥侧常量因此改名为 `TASK_CAPABILITY_PLACEHOLDER`（只用于任务侧兼容列）。
        旧名 `CAPABILITY` 已被删除 —— 它的存在会让人以为桥还在声明能力标签。
        """
        self.assertEqual(ba.TASK_CAPABILITY_PLACEHOLDER, "agent_task")
        self.assertFalse(hasattr(ba, "CAPABILITY"), "桥不再声明能力标签，CAPABILITY 应已移除")

    def test_register_payload_carries_no_capability_tags(self):
        """注册 payload 里不该再有 capabilities / affinity / skills。

        平台不给 Agent 打能力标签：主 Agent 只读能力自述（strengths）、
        accept 边界、并发与战绩。桥若继续上报标签，会让人误以为它们还参与匹配。
        """
        from unittest import mock

        posted = []

        def fake_api(base, path, body=None, **kw):
            if body is None:
                return {"workers": []}
            posted.append((path, body))
            return {"worker": {"id": "wk_x"}}

        args = SimpleNamespace(provider="dsh", concurrency=2, accept="read", strengths="擅长读代码")
        with mock.patch.object(ba, "api", fake_api), \
                mock.patch.object(ba, "_save_state", lambda *a, **k: None):
            wid = ba.load_worker("http://127.0.0.1:1", "dsh", "桥", args)

        self.assertEqual(wid, "wk_x")
        self.assertTrue(posted, "桥启动时必须注册 Worker")
        payload = posted[0][1]
        for key in ("capabilities", "affinity", "skills"):
            self.assertNotIn(key, payload)
        self.assertEqual(payload["strengths"], "擅长读代码")


if __name__ == "__main__":
    unittest.main()


class TestClaudeStreamNotMisjudged(unittest.TestCase):
    """claude 改走 stream-json 后，事件流不能被当成失败特征扫描。

    实测事故：一次完全成功的执行（8 轮工具调用、产出完整正文），
    因为事件流里 system prompt 含 "authentication required" 字样，
    被 detect_cli_failure 判成「WorkBuddy CLI 未登录」，
    平台只收到一句 83 字符的错误提示，真正的产出被丢弃。
    """

    def test_successful_stream_with_auth_words_is_not_failure(self):
        stdout = "\n".join([
            # system prompt 里出现 auth 字样 —— 这是误判来源
            '{"type":"system","subtype":"init","model":"m","tools":["Bash"],'
            '"note":"if you see authentication required, please use /login"}',
            '{"type":"assistant","message":{"content":[{"type":"text","text":"答案正文"}]}}',
            '{"type":"result","subtype":"success","is_error":false,"result":"答案正文"}',
        ])
        got = ba.detect_cli_failure_for("claude", stdout, "", "答案正文")
        self.assertIsNone(got, "成功的事件流不该被判成失败")

    def test_real_error_in_result_event_is_detected(self):
        stdout = "\n".join([
            '{"type":"result","subtype":"error_during_execution","is_error":true,'
            '"result":"API Error: 401 Unauthorized"}',
        ])
        got = ba.detect_cli_failure_for("claude", stdout, "", "")
        self.assertIsNotNone(got)
        self.assertEqual(got["kind"], "auth")

    def test_quota_in_result_event_maps_to_quota(self):
        stdout = '{"type":"result","is_error":true,"result":"Credit balance is too low"}'
        got = ba.detect_cli_failure_for("claude", stdout, "", "")
        self.assertIsNotNone(got)
        self.assertEqual(got["kind"], "quota")
