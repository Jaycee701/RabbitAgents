"""前端加载冒烟（2026-12-03 优化）：node + Proxy DOM shim 按 index.html 顺序加载全部 JS。

为什么不用 Playwright：项目定位是单机零依赖（Python 标准库 + 原生前端，
无构建），为此引入浏览器测试栈与定位相悖。node 已用于语法校验（--check），
这里复用它做**加载期运行时**验证 —— 静态检查抓不到的这类问题在这里现形：

- 顶层 `STATE.X = ...` 在 STATE 定义前执行（ReferenceError，整文件加载失败）；
- 解构/导出名与实际定义不符（加载即抛）；
- 其它任何「语法合法但一加载就炸」的顶层代码。

shim 用 Proxy 吸收任意属性访问/调用，boot 不会真的跑（DOMContentLoaded
被吞），只验证「加载不抛异常」。
"""
from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"

NODE_SCRIPT = r"""
const fs = require("fs");
const vm = require("vm");
// 路径从环境变量读（单字符串），避开 argv 引号被 shell 拆散的问题
const files = JSON.parse(process.env.RABBIT_SMOKE_FILES);
// absorb-everything shim：任意属性访问返回可调用/可索引的 Proxy
function absorb() {
  const fn = function () { return proxy; };
  const proxy = new Proxy(fn, {
    get: (t, k) => {
      if (k === Symbol.toPrimitive) return () => "";
      if (k === "then") return undefined;          // 别被当 thenable
      if (k === "length") return 0;
      if (k === "includes" || k === "startsWith" || k === "indexOf") return () => -1;
      if (k === "some" || k === "every" || k === "find" || k === "filter" || k === "map" || k === "forEach" || k === "reduce") return () => [];
      if (k === "split") return () => [];
      return proxy;
    },
    set: () => true,
    apply: () => proxy,
    construct: () => proxy,
  });
  return proxy;
}
const doc = absorb();
// sandbox 本身做成 absorb Proxy：window.UiKit = ... 这类「挂到 window 上的
// 全局」会真的落到全局对象上（浏览器语义），未定义的属性访问仍被吸收
// （addEventListener 等 DOM 调用不会让 boot 真跑）。
const target = {
  console: { log: () => {}, warn: () => {}, error: () => {} },
  document: doc,
  localStorage: absorb(),
  location: absorb(),
  navigator: absorb(),
  fetch: () => Promise.resolve(absorb()),
  EventSource: absorb(),
  setTimeout: () => 0, clearTimeout: () => {}, setInterval: () => 0, clearInterval: () => {},
  Date, Math, JSON, Promise, Set, Map, Array, Object, String, Number, Boolean, RegExp, Error,
};
const sandbox = new Proxy(target, {
  get: (t, k) => (k in t ? t[k] : absorb()),
  set: (t, k, v) => { t[k] = v; return true; },
});
sandbox.window = sandbox;   // window 就是全局对象（浏览器语义）
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
// 拼接成**单个脚本**再跑：浏览器经典脚本共享全局词法环境
// （ui-kit.js 的顶层 const UiKit 对 app-boot.js 可见），而 vm 逐文件
// runInContext 的 const/let 不跨调用共享 —— 逐文件跑会误报
// 「UiKit is not defined」这类浏览器里根本不存在的错误。
const combined = files.map((f) => fs.readFileSync(f, "utf-8")).join("\n;\n");
try {
  vm.runInContext(combined, sandbox, { filename: "frontend-bundle" });
} catch (e) {
  console.error(`LOAD FAIL: ${e.message}`);
  process.exit(1);
}
console.log("smoke-ok");
"""


class TestFrontendRuntimeSmoke(unittest.TestCase):
    def test_all_scripts_load_without_runtime_error(self):
        # index.html 的脚本顺序（加载顺序依赖：core → analytics → …）
        html = (FRONTEND / "index.html").read_text(encoding="utf-8")
        import re

        files = [m.group(1) for m in re.finditer(r'src="(/[^"]+\.js)"', html)]
        self.assertTrue(files, "index.html 里没找到脚本")
        paths = [str(FRONTEND / f.lstrip("/")) for f in files]
        for p in paths:
            self.assertTrue((FRONTEND / p).exists(), f"脚本不存在：{p}")
        env = {**__import__("os").environ, "RABBIT_SMOKE_FILES": json.dumps(paths)}
        proc = subprocess.run(
            ["node", "-e", NODE_SCRIPT],
            capture_output=True, text=True, timeout=60, env=env,
        )
        self.assertEqual(
            proc.returncode, 0,
            f"前端脚本加载期运行时错误：\n{proc.stdout}\n{proc.stderr}",
        )
        self.assertIn("smoke-ok", proc.stdout)


if __name__ == "__main__":
    unittest.main()
