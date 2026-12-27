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
| CLI | 独立进程 `hermes-mobile-partner up` | `hermes gateway attach --start` |

## 仓库结构

| 目录 | 内容 |
|---|---|
| `plugin/core/hermes_companion/` | 宿主无关核心：配对 / 设备 / 票据 / 桥 / WS 透传 / 建任务策略 / 隧道 / 双宿主适配器 |
| `plugin/core/tests/` | 314 项单测 + 5 跳过（`python -m pytest`） |
| `plugin/plugin.yaml` | 插件清单（`kind: standalone`，`requires_hermes >= 0.23`） |
| `plugin/desktop/plugin.js` | 渲染进程半：侧栏导航「Hermes移动伴侣」+ 面板 UI，纯 ESM |
| `plugin/dashboard/plugin_api.py` | 面板后端薄壳：同进程内起桥、出码、取设备列表 |
| `scripts/install-plugin.sh` | 安装到 `$HERMES_HOME`，并同步 desktop 半的副本与版本指纹 |
| `tools/spikes/` | P0/P1 只读探针（surface、鉴权门、CLI 会话同源） |
| `tools/smoke/` | 桥冒烟（真端口 10 项）+ M2 真实网关链路（`p2_ws_real_smoke.py`） |
| `services/tunnel-enroll-hermes/` | 固定地址开通服务（Cloudflare Worker，`hermes-enroll.aimobile.top`）；与 DSH 的 `dsh-tunnel-enroll` 完全隔离 |

## 安装（Git 直装，用户路径，无需本地脚本）

`plugin/` 是自包含包：`plugin/core/hermes_companion` 随包发布，安装后不缺核心。
公开仓库，任何人都能从 GitHub 安装到指定提交，不依赖克隆本仓库或跑安装脚本：

```bash
hermes plugins install yelter666/HMP-plugin#plugin \
  --ref <40-hex-sha> --yes-deps --enable
```

安装后 Hermes 自己把 `plugins/hermes-mobile-partner/desktop/` 镜像成
`desktop-plugins/hermes-mobile-partner/` 并写 `.hermes-package.json` 指纹；
只有等不及 Rescan 时才需要下面的本机安装脚本。

**升级**：`hermes plugins update hermes-mobile-partner`（走 `git ls-remote`，推 `main` 即生效）。

### 通过 Hermes Market 的「+」安装（官方插件市场图形界面）

不用开终端，Hermes Desktop 自带安装入口：

1. 左侧栏点 **Hermes Market**
2. 顶部切到 **插件** 标签（在「技能」左边）
3. 右上角点 **＋**（在「…」菜单左边）
4. 弹出「安装插件」对话框，提示「在安装前查看此仓库包含哪些组件。」
5. 在 **仓库** 输入框填入下表中的地址 → 点 **检查仓库**
6. 确认探测到 agent + desktop 组件后完成安装；回到侧栏点「Hermes移动伴侣」

**「仓库」框只认这三种写法**（2026-12-08 用桌面端 `probePluginRepo()` 实测）：

| 粘进「仓库」框 | 结果 |
|---|---|
| `https://github.com/yelter666/HMP-plugin#plugin` | ✅ 推荐，完整 URL + `#plugin` 指向包所在子目录 |
| `https://github.com/yelter666/HMP-plugin/tree/main/plugin` | ✅ 直接粘浏览器地址栏里的 URL |
| `yelter666/HMP-plugin/plugin` | ✅ 简写，不带 `https://github.com/` 前缀 |

两个高频踩坑，都是**地址写法**问题，不是仓库坏了：

- **别把 `/plugin` 直接拼在完整 URL 后面**：`https://github.com/yelter666/HMP-plugin/plugin`
  会被当成仓库路径去 clone，报 `repository not found`。完整 URL 必须用 `#plugin`，
  不能用 `/plugin`；只有不带前缀的简写才用 `/plugin`。
- **别用裸仓库地址** `https://github.com/yelter666/HMP-plugin`：能 clone，但安装器只在
  仓库根目录找 `plugin.yaml` / `desktop/plugin.js`，而本包清单在 `plugin/` 子目录，
  于是报 `No agent or desktop plugin artifacts found in this repository.`

已经装过再点安装会提示 `already exists. Enable force reinstall to replace it.`，
那是**正常的**——说明它认出了同一份包，不是重复安装失败。

**安全扫描误报**：如果安装被 `Security Scan blocked … BLOCKED community-source +
criminal-findings (89 findings)` 拦下，那是扫描器把插件正常功能（`cloudflared` 隧道、
`127.0.0.1:3181` 本机 API、`subprocess` 管进程）当成风险特征的误报，不是恶意代码。
Market 图形界面没有强制安装开关，改用命令行加 `--force` 绕过即可：

```bash
hermes plugins install 'yelter666/HMP-plugin#plugin' --force --yes-deps --enable
```

若这台机器的代理对 GitHub 返回 502、图形界面和命令行都 clone 不下来，
本地已有仓库时可跳过联网：`scripts/install-plugin.sh`（直接装本仓库的 `plugin/` 目录），
或把本地目录放到 `$HERMES_HOME/plugins/hermes-mobile-partner/` 后
`hermes plugins adopt hermes-mobile-partner` 接管为受跟踪安装。

> 本期**不走**官方策展目录（决策与依据见 `docs/distribution.md`）。
> `catalog/hermes-mobile-partner.yaml` 已备好并 pin 到当前版本，契约稳定后再提 PR；
> 在那之前 `hermes plugins search companion` 搜不到我们，这是预期行为，不是装错了。

## 安装（本机调试快捷方式）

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
cd plugin/core
python -m pytest          # 314 passed, 5 skipped
node ../services/tunnel-enroll-hermes/test/enroll-worker.mjs   # 28 通过（零网络）
```

- 探针与冒烟只读，真端口跑：`python tools/smoke/p1_bridge_smoke.py`
- 面板打不开：设置 → 能力/插件 → 确认「桌面」开关；仍不行退出并重启 Hermes Desktop（桌面半只在启动与 Rescan 加载）；诊断 `hermes doctor`
- 「远程」卡片只有 **临时地址**（`https://xxx.trycloudflare.com`），每次重连都换一个：
  这台机器还没开通固定地址。固定地址需要一次性「开通」——把开通凭据写到
  `$HERMES_HOME/companion/cloudflare.env`（模板见 `services/tunnel-enroll-hermes/cloudflare.env.example`，
  方案 A 只填 `HERMES_ENROLL_TOKEN`），重启插件后在面板点「开通固定地址」即可拿到
  `hermes-xxxx.aimobile.top`。没有凭据时插件不会假装能开通（0.2.6 起会直接说明缺哪个键），
  临时隧道照旧可用，只是地址会漂移、扫码后不久可能失效。
- 「远程」卡片曾经显示过 `hermes-xxxx.aimobile.top`，现在又变回临时地址：
  **本机开通记录丢了**。固定地址三件套里，隧道与 DNS 在 Cloudflare 侧不会自己消失，
  第三件 `$HERMES_HOME/companion/tunnel-named.json` 在本机——重装/重置 Hermes、
  手动清 `~/.hermes` 都会把它带走，插件读不到记录就退回 quick 隧道。
  云上那半还在时不用重新开通，本机 `~/.cloudflared/cert.pem` 还有授权就能直接找回：

  ```bash
  bash scripts/restore-fixed-address.sh          # 自动挑 DNS 已生效的 hermes-* 隧道
  bash scripts/restore-fixed-address.sh hermes-2ec2f3c918   # 或点名
  ```

  脚本取回隧道令牌、写回记录（0600）、重启网关并验证 `/health`，云上不新建任何东西。
- 面板能开、但点「生成配对码」没有任何反应（两个通道都一样），日志里有
  `Failed to load plugin 'hermes-mobile-partner': No __init__.py in ~/.hermes/plugins/hermes-mobile-partner`：
  **插件缺 agent 侧入口**。新版 Hermes 的目录插件加载器要求 `plugin.yaml` 同级有 `__init__.py`
  且暴露 `register(ctx)`；缺它整个插件被判加载失败，`/api/plugins/hermes-mobile-partner/*` 不再挂载，
  面板还在渲染但每个请求都到不了后端。0.2.5 起已随包发布该文件，升级方式：
  `hermes plugins update hermes-mobile-partner` 后重启 Hermes Desktop（或 ⌘K → Reload desktop plugins）。
- 面板能开、但顶部一直「桥未启动」且出现 `Plugin not found`：**插件装了没启用**。宿主对未启用插件的 `/api/plugins/<name>/*` 一律回 404，桌面半照样渲染，所以看起来像「桥挂了」。修：`hermes plugins enable hermes-mobile-partner`，然后 ⌘K → `Reload desktop plugins`。安装脚本已内置这一步，手动拷贝文件时要自己补。

## 远程连接（固定地址）

面板上有两种连接方式：**局域网**（同一 Wi-Fi，手机直连 `http://<mac>:3181`）与**远程**。
选远程时插件保证地址长期不变：

```
https://hermes-8f3a91c2d4.aimobile.top     ← 首次开通后固定，重启不漂移
```

生命周期（`tunnel.py` 的 `TunnelManager`）：

1. `POST /tunnel/provision` → 开通器分配/复用命名隧道，落 `$HERMES_HOME/companion/tunnel-named.json`（0600）。
   **幂等**：同一台机器重复点不会重建隧道、不会换域名，端口漂移只重写 ingress。
2. `POST /tunnel/start` → 以 `TUNNEL_TOKEN` 环境变量（不进 argv）拉起
   `cloudflared tunnel run`，就绪判据是日志出现 `Registered tunnel connection`。
3. 面板在连接方式下方显示「固定地址 · hermes-xxxx.aimobile.top」并可一键复制。

没有开通凭据的机器不会看到那一行，选远程会退到 quick tunnel
（`https://<random>.trycloudflare.com`，地址每次重启都变）——**先能连，再谈固定地址**。

开通凭据放在 `$HERMES_HOME/companion/cloudflare.env`（0600），两种方案二选一：

| 方案 | 需要填 | 适用 |
| --- | --- | --- |
| **A · 宿主分发**（推荐） | `HERMES_ENROLL_TOKEN` | 普通用户，不需要任何 Cloudflare 账号 |
| **B · 自管直连** | `HERMES_CF_API_TOKEN` + `ACCOUNT_ID` + `ZONE_ID` | 自己就是 zone owner |

两条都配时方案 A 优先（`provisioner_from()`）。模板见
`services/tunnel-enroll-hermes/cloudflare.env.example`，Worker 部署见同目录 `README.md`。

**cloudflared 从哪来**：按 `HERMES_CLOUDFLARED` 环境变量 → `PATH` → 常见私有缓存的顺序找
（含 `/opt/homebrew/bin`、`/usr/local/bin`，以及其它工具已经装好的副本
`~/.dsh/cloudflared/<ver>/<os>-<arch>/cloudflared`、wrangler 的版本缓存）。
GUI 应用启动的进程继承不到用户 shell 的 `PATH`，「我明明装了却说没装」基本都是这个原因；
`GET /tunnel` 的 `binary` 字段会直接告诉你它用的是哪一个可执行文件。

**控制面不外露**：经隧道进来的请求 `remoteAddress` 是 `127.0.0.1`，插件靠
`CF-Connecting-IP` / `CF-Ray` / `CF-Visitor` / `CF-IPCountry` 判「非本机」
（`provision.is_edge_request()`），拒掉 `/start`、`/stop`、`/pairing`、`/revoke` 等接口并回
403 `NOT_LOCAL`。固定地址只开放数据面，不开放控制面。

**User-Agent 是硬要求**：`aimobile.top` 这个 zone 开着浏览器完整性检查，默认 UA
`Python-urllib/3.x` 会被挡（`403 error code: 1010`）——同一枚凭证用 `curl` 200、用裸 urllib
403，差别只在 UA。开通器固定发 `Hermes-Mobile-Partner/<version>`；自建 Worker 换域名时要么
沿用这个 UA，要么在 WAF 上为该路由开例外。

## 面板：两条通道、两张配对码

面板顶部是应用图标 + 产品名 + 主机状态，右侧「停止连接」为两段式确认（避免误触断掉在用手机）。
下方两张连接卡并列：**局域网**与**远程**各自显示地址、状态、「开启连接 / 生成配对码 / 重新连接」
与**专属二维码**。后端 `status.pairings` 按 `lan` / `tunnel` 分别签发，切通道不再把另一张码作废；
旧客户端仍可读 `status.pairing`（当前主通道）。远程未开通固定地址时，卡里直接给「开通固定地址」按钮。

## 连接加固

| 措施 | 实现 | 作用 |
|---|---|---|
| 零入站端口 | cloudflared 主动出站；DNS 用 CNAME 指向 `<tunnel-id>.cfargotunnel.com` | 路由器无需开端口，公网扫不到真实 IP |
| 固定地址 + 兜底 | 命名隧道优先；无凭据退回 quick tunnel 并明确标「临时地址」 | 地址长期稳定，降级路径可见 |
| WS Host 一致 | ingress 的 `originRequest.httpHostHeader` 固定为对外域名 | 避免 `host_mismatch` 导致 WebSocket 升级被拒 |
| Host 白名单 | 桥只认回环 / 私网 IP / 当前配对地址 / `*.trycloudflare.com` / 显式白名单 | 挡 DNS rebinding；未知 Host 返回 403 |
| 隧道自愈 | 后台 watchdog 每 5s 检查子进程，死了按 2s→30s 退避重拉 | cloudflared 被杀后自动恢复，不必回到电脑前手点 |
| 管理面不外露 | 插件 `/start`、`/stop`、`/pairing`、`/revoke` 拒 CF 边缘头 | 隧道只开放数据面 |
| 可选 Cloudflare Access | `HERMES_TUNNEL_REQUIRE_ACCESS=1` + Access 身份/服务令牌头 | 认证在 Cloudflare 边缘完成，未认证请求到不了桥；LAN 不受影响 |
| 凭证落盘 | tunnel token 0600，且只走 `TUNNEL_TOKEN` 环境变量，不进 argv / 日志 / 诊断 | `ps` 与面板都看不到 token |

开通 Access 时，在 Zero Trust 里给远程子域建 Access 应用与策略（建议服务令牌），
手机端按策略发送 `CF-Access-Client-Id` / `CF-Access-Client-Secret`；桥侧可选校验
`CF-Access-Authenticated-User-Email`（`cloudflare.env.example` 有模板）。不启用 Access 时行为不变。

## 目录上架与风险披露

目录条目草案在 `catalog/hermes-mobile-partner.yaml`。提交方式： fork `NousResearch/hermes-agent` →
把该文件放到 `plugin-catalog/hermes-mobile-partner.yaml`（`sha` 换成发布提交的 40 位 SHA）→
在对应 checkout 跑 `hermes plugins validate plugin --install-deps --json` → 由仓库 owner 提 PR
等待人审。目录只接受人审条目，没有自助注册；每次改 pin 都是新 PR。

`validate` 会在 `security scan` 报 5 条 `caution`（`constants.py:47`、`provision.py:314`、
`tunnel.py:81/111/207` 的 `tunnel_service`）：远程连接会拉起 `cloudflared tunnel`。
这不是 dangerous，但审阅者会逐条看，所以在此如实披露运行时行为：

- **网络**：桥监听 `0.0.0.0:3181–3185`（本机局域网可达）；选择远程连接时启动 cloudflared 隧道，流量经 Cloudflare；不向第三方服务上报遥测。
- **子进程**：`hermes gateway tickets --serve --json`（取票）、`hermes gateway attach --start`（CLI 宿主）、`cloudflared tunnel run`（命名隧道，token 走 `TUNNEL_TOKEN` 环境变量不进 argv）/ `cloudflared tunnel --url`（无凭据时的 quick 兜底）。
- **文件**：只在 `$HERMES_HOME/companion/` 下写本插件自己的设备/配对/隧道状态；`workspace.list` 只读列举宿主主目录内的目录，限定主目录、单层 200 条封顶、跳过隐藏项。
- **凭据**：设备令牌留在手机 Keychain；**隧道 token 只存在本机 `companion/tunnel-named.json`（0600）**，不进日志、不进面板响应、不进诊断包（`snapshot()` 明确过滤）；开通凭据读自 `companion/cloudflare.env`（0600）或同名环境变量；插件不读取 `.env`、`auth.json`、浏览器或其他厂商的凭据存储，也不保存 Hermes 账户令牌。
- **审批**：插件不自动批准任何宿主操作，不改动 Hermes 核心行为，桌面半只用官方 plugin SDK 的公开插槽。

## 与移动端仓库的关系

- 协议规则的**唯一真源**是 `contract-vectors.json`（配对 / 关闭码 / RPC 帧 / 会话字段别名 / 不变量），位于 **Hermes-Mobile-Partner/contracts/**；改协议必须先改契约，再改两端实现与本仓库的桥。
- 桥的白名单 30 条清单只有一处：`plugin/core/hermes_companion/proxy.py`（读会话 + 四条执行 + 建任务选单 + 审批澄清）。
- 桥自有关闭码 `4401 / 4403 / 4500 / 4501 / 4503`，`1012` 原样透传；**不复用** Hermes 原生码——`4009` 是 session busy，不是设备撤销。
- 手机端 `ws://<bridge>/ws`，带 `Authorization: Bearer dt_…` 与子协议 `hermes-companion-v1`。

## 许可

MIT，见 `LICENSE`。仓库：<https://github.com/yelter666/HMP-plugin>。
