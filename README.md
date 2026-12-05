# HMP-plugin · Hermes移动伴侣桌面插件

用 Hermes 官方扩展点挂一块桌面面板，把 iPhone / iPad 连到本机的 Hermes：面板出配对码，手机扫码即连，之后在手机上跑会话、建任务、审批。

本仓库是**桌面侧**：宿主无关核心 + 插件包 + 安装脚本 + 探针。移动侧（iOS / iPadOS App、Android 骨架、双端契约真源）在另一个仓库 **Hermes-Mobile-Partner**。

## 目标架构（薄桥 + 透传）

```
iPhone / iPad ──dt_ 设备令牌（LAN / 隧道）──► 桥（0.0.0.0:3181，单机唯一）
                                              │ 一次性票据 + 原样转发
                                              ▼
                              Hermes Gateway 127.0.0.1:49290（launchd，绑回环）
                              ├─ session authority（canonical）
                              └─ /api/ws 事件重放（replay_epoch / snapshot_required）
```

上游保持回环，不为 Web UI 设密码；LAN 只由桥监听。`hermes serve` 绑非回环会直接退出进程，所以桥不是可选设计。

桥有两个宿主，共用同一份核心：

| 宿主 | 桥在哪 | 网关谁拉起 |
|---|---|---|
| 桌面 | 插件进程内线程 | Desktop 已持有 |
| CLI | 独立进程 `hermes-companion up` | `hermes gateway attach --start` |

## 仓库结构

| 目录 | 内容 |
|---|---|
| `core/hermes_companion/` | 宿主无关核心：配对 / 设备 / 票据 / 桥 / WS 透传 / 建任务策略 / 隧道 / 双宿主适配器 |
| `core/tests/` | 109 项单测 + 1 跳过（`python -m pytest`） |
| `plugin/plugin.yaml` | 插件清单（`kind: standalone`，`requires_hermes >= 0.23`） |
| `plugin/desktop/plugin.js` | 渲染进程半：侧栏导航「Hermes移动伴侣」+ 面板 UI，纯 ESM |
| `plugin/dashboard/plugin_api.py` | 面板后端薄壳：同进程内起桥、出码、取设备列表 |
| `scripts/install-plugin.sh` | 安装到 `$HERMES_HOME`，并同步 desktop 半的副本与版本指纹 |
| `tools/spikes/` | P0/P1 只读探针（surface、鉴权门、CLI 会话同源） |
| `tools/smoke/` | 桥冒烟（真端口 10 项）+ M2 真实网关链路（`p2_ws_real_smoke.py`） |

## 安装

```bash
bash scripts/install-plugin.sh          # 装到 ~/.hermes
HERMES_HOME=/path/to/home bash scripts/install-plugin.sh   # 装到指定 HERMES_HOME
```

脚本不带 `--delete`：目标目录已有文件不会被删。装完只需做一次：

1. 打开 Hermes Desktop
2. ⌘K → `Reload desktop plugins`
3. 点侧栏导航的「Hermes移动伴侣」（英文界面为 Hermes Mobile Partner），手机扫码即连

> 桌面端只从 `<hermes home>/desktop-plugins/<name>/plugin.js` 读脚本，这份副本平时由 Electron 的 reconcile 从 `plugins/<name>/desktop/` 镜像过来，只在 Rescan 或重启时发生；脚本里直接写，省掉「装完看不见」的坑。

## 验证

```bash
cd core
python -m pytest          # 109 passed, 1 skipped
```

- 探针与冒烟只读，真端口跑：`python tools/smoke/p1_bridge_smoke.py`
- 面板打不开：设置 → 能力/插件 → 确认「桌面」开关；仍不行退出并重启 Hermes Desktop（桌面半只在启动与 Rescan 加载）；诊断 `hermes doctor`

## 与移动端仓库的关系

- 协议规则的**唯一真源**是 `contract-vectors.json`（配对 / 关闭码 / RPC 帧 / 会话字段别名 / 不变量），位于 **Hermes-Mobile-Partner/contracts/**；改协议必须先改契约，再改两端实现与本仓库的桥。
- 桥的白名单 30 条清单只有一处：`core/hermes_companion/proxy.py`（读会话 + 四条执行 + 建任务选单 + 审批澄清）。
- 桥自有关闭码 `4401 / 4403 / 4500 / 4501 / 4503`，`1012` 原样透传；**不复用** Hermes 原生码——`4009` 是 session busy，不是设备撤销。
- 手机端 `ws://<bridge>/ws`，带 `Authorization: Bearer dt_…` 与子协议 `hermes-companion-v1`。

## 许可

MIT，见 `LICENSE`。仓库：<https://github.com/yelter666/HMP-plugin>。
