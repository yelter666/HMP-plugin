/**
 * Web dashboard 侧的占位入口（P1 不交付 web UI）。
 *
 * 为什么留这个文件：`dashboard/manifest.json` 的 `entry` 必须指向真实存在的
 * 模块，否则 web dashboard 加载插件时会报错——而桌面面板并不需要它。
 *
 * P2 若要给 web 端做同款面板，在这里用 `window.__HERMES_PLUGIN_SDK__` 注册；
 * 那是与桌面 SDK **完全不同**的一套 API，不要照抄 desktop/plugin.js。
 *
 * 桌面端面板见 ../desktop/plugin.js。
 */
export default {}
