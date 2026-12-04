/* 主题引导：必须在首屏绘制前决定 html[data-theme]。
 *
 * 为什么单独一个文件、而且放在 <link rel="stylesheet"> 之前：
 *  - 内联 <script> 被 CSP 禁掉了（script-src 'self'），这是安全设计，不该为它放宽；
 *  - 放在样式表之前：浏览器还没拿到 CSS，更没有画第一帧，不会出现「先白后黑」的闪烁。
 *
 * 取值优先级：用户显式选过（localStorage）→ 系统偏好 → 浅色。
 * 存 localStorage 而不是设置表：这是纯前端偏好，走 /api/settings 会多一次网络
 * 往返 + 一次 SSE 广播，还会让「换台机器看着不一样」变成配置同步问题。
 */
(function () {
  var theme = "light";
  try {
    var saved = localStorage.getItem("rabbit.theme");
    if (saved === "dark" || saved === "light") {
      theme = saved;
    } else if (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches) {
      theme = "dark";
    }
  } catch (e) {
    /* 隐私模式禁读 localStorage：退回浅色，不影响使用 */
  }
  document.documentElement.setAttribute("data-theme", theme);
})();
