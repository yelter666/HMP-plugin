# Hermes移动伴侣 · 插件包

统一包（一个目录同时供 agent 侧、桌面 UI、后端路由使用）。安装到
`$HERMES_HOME/plugins/hermes-mobile-partner/` 后，桌面端会加载 `desktop/plugin.js`。

## 结构

```
plugin/
├── plugin.yaml              # agent 侧清单（名称/版本/requires_hermes）
├── dashboard/
│   ├── manifest.json        # web dashboard 清单（P1 隐藏 tab，仅占位）
│   ├── web.js               # web dashboard 占位入口（P2 才做 UI）
│   └── plugin_api.py        # 后端命名空间 /api/plugins/hermes-mobile-partner/*
├── desktop/
│   └── plugin.js            # 桌面面板 + 侧栏导航入口（纯 ESM，无构建）
└── core/                    # 宿主无关核心，随包一起发布（自包含）
    ├── hermes_companion/    # 配对 / 设备 / 票据 / 桥 / WS 透传 / 建任务策略
    ├── tests/               # 182 项单测 + 1 跳过
    └── pyproject.toml       # 仅开发 / CI 使用
```

`plugin_api.py` 把同级的 `core/` 插入 `sys.path`。核心包随 `plugin/` 一起发布，
市场按 `subdir: plugin` 安装时无需再复制任何东西；`scripts/install-plugin.sh`
只是本机调试时跳过 Rescan 等待的快捷方式。

## 两个 SDK 不要混用

| 端 | 入口 | API |
|---|---|---|
| 桌面 App | `desktop/plugin.js` | `@hermes/plugin-sdk`（`ctx.register`） |
| Web dashboard | `dashboard/web.js` | `window.__HERMES_PLUGIN_SDK__` |

只有后端 `plugin_api.py` 的 `/api/plugins/<id>` 命名空间是两者共用的。

## 面板能做什么

- 品牌头：应用图标 + 名称 + 主机状态；「停止连接」两段式确认
- 两条通道并列：局域网 / 远程各自显示地址、状态与「开启连接 / 生成配对码」
- 两张配对码：`status.pairings.lan` 与 `status.pairings.tunnel` 各自独立，6 位、5 分钟、一次一用
- 远程：固定地址优先，未开通时给「开通固定地址」按钮；断线显示原因与一键重连
- 设备：逐台列出、在线标记、两段式移除；诊断摘要不含令牌/票据/本地路径

## 二维码怎么来的

面板不画图也不引第三方库：`/status` 的 `pairings.<mode>.qr` 是后端
`core/hermes_companion/qr.py`（零依赖、Byte 模式、纠错 M、版本 1–10）生成的
`data:image/svg+xml` URI，面板只是 `<img src>`。载荷含局域网地址与一次性码，
**不经过任何在线二维码服务**。手机端 `ScannerView` 只收 `.qr` 且校验
`hermes://pair` 前缀，与「复制连接链接」走同一条解析路径。

## 桥自持的方法（不经网关）

`workspace.list` 由桥自己答，不适合放进代理白名单：它读的是宿主文件系统。
实现在 `core/hermes_companion/workspace.py`，只读、只列目录、限定在主目录内、
单层 200 条封顶、跳过 `.` 开头目录；越界返回 `PATH_OUTSIDE_HOME` 错误帧。
拦截点在 `bridge.py::_serve_local`，这类帧**不会被转发给上游**。

手机端用它实现「工作区 = 桌面版输入框的『+ → 文件夹…』」，选中的目录存在本地
偏好 `HMDefaultWorkspace`，新建任务时作为 `cwd` 传给 `session.create`。

注意网关的 `complete.path` 走不通：对非 local 终端后端一律回 `{"items": []}`。

## 已知边界

- 二维码容量：版本 10 / 纠错 M 约 213 字节。超长隧道域名会退回「只有配对码 + 链接」，不会画错码。
- 快速隧道地址会漂移；面板标「临时地址」，云端 pairing 地址变化时自动作废旧远程码。
- 应用图标以 data URI 内嵌在 `desktop/plugin.js`：桌面端只镜像单文件，不带 assets 目录。
