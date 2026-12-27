# Hermes移动伴侣 —— 插件分发与升级方案

> 定稿日期：2026-12-08 ｜ 基线版本：插件 0.1.9 / App 1.0 ｜ 依据：本机 Hermes `0.23.2` 实测
> 更新：2026-12-10 —— 插件 0.2.4（新增桥侧 `stream.replay` 补帧、在途提交宽限期
> `PROMPT_GRACE_SECONDS`；此前的 0.2.3 含 REST 删除补齐 `expected_generation`、
> `llm.oneshot` 放行、隧道 stdout 排空、诊断降级码与断线现场），兼容矩阵见第 6 节。
>
> 本文所有结论都来自**实测**（`hermes plugins --help` / `validate` / `plugin_catalog.py` /
> `plugins_updates.py` / `plugin-catalog/README.md`），不是推测。凡未实测的都标了「待验证」。

---

## 0. 结论先行

> **决策（2026-12-08）**：走 **B（Git 直装）+ D（应用内引导）** 两条。
> 官方目录（A）暂不提交，官网离线包（C）暂不做。

| 问题 | 结论 |
|---|---|
| 有没有官方插件市场？ | **有**，是策展目录（curated catalog），当前 **2917 条**，Desktop 端有 `/marketplace` 页面 |
| 我们能不能上？ | **能**。`hermes plugins validate` 已判定 `Validation passed`（仅 security scan 为 caution 级，非 dangerous） |
| 上架后怎么升级？ | **只能靠向 `hermes-agent` 提 SHA-bump PR**，目录明令禁止插件自带自更新器 |
| 本期走哪条？ | **B + D**：Git 直装做安装/升级主路径，App 内提示词做兜底引导 |
| 为什么不上目录？ | 目录更新受制于外部人审（每次发版等 PR 合并），而 B 推 `main` 即生效；插件仍在快速迭代期，先保住发版速度 |
| 什么时候再上目录？ | 插件契约稳定、发版频率降到月度以下时，把 `catalog/hermes-mobile-partner.yaml` 提 PR 即可（条目已写好并 pin 到 0.1.9） |

一句话：**安装与升级都收敛到 `hermes plugins install yelter666/HMP-plugin#plugin` 这一条命令**，
App 内的提示词直接把这行命令交给桌面端 Hermes 执行，用户不需要知道 GitHub、也不需要下载 zip。

### 0.1 两条渠道的分工

| 渠道 | 承担什么 | 具体形态 |
|---|---|---|
| **B · Git 直装** | 安装 + 升级的唯一真源 | `hermes plugins install yelter666/HMP-plugin#plugin`；升级 `hermes plugins update hermes-mobile-partner`（走 `git ls-remote`，推 `main` 即生效） |
| **D · 应用内引导** | 让不会开终端的用户也能装 | App 启动页第 2 步的「复制提示词」卡片，文案里已写死上面那条命令，粘给桌面端 Hermes 即可 |

### 0.2 为什么不选 A / C（决策依据）

- **不选 A（目录）**：规则 1 要求人工合并、规则 4 要求每次 SHA bump 都走新 PR。插件现在每次发版都改桥契约（0.1.8→0.1.9 就动了配对码语义），等 PR 合并会把发版节奏绑在别人的审核队列上。目录条目的价值是「陌生用户能搜到」，而我们的获客路径是 App 内引导——用户先装 App，再由 App 教他装插件，搜索不是瓶颈。
- **不选 C（官网 zip）**：本地包没有 origin，`check-updates` 直接归为 manual/unupdatable，等于放弃升级能力，要自己造一套更新基建。规则 3 的措辞（"Keep the updater in the standalone distribution"）说明官方预期独立分发版自带更新器——那正是 B 已经免费给我们的东西。

---

## 1. 实测基线：Hermes 提供了哪些分发能力

| # | 能力 | 实测证据 | 对我们的意义 |
|---|---|---|---|
| 1 | 策展目录 2917 条，在线 JSON | `LIVE_CATALOG_URL = https://hermes-agent.nousresearch.com/docs/api/plugin-catalog.json`（`plugin_catalog.py:40`） | 上架后用户搜索即得，无需发版 |
| 2 | 三级 tier + 9 个分类 | `CATALOG_TIERS = ("official","verified","community")`、`CATALOG_CATEGORIES`（`plugin_catalog.py:34-39`） | 我们属 `community` / `desktop` |
| 3 | 必须钉死 40 位 SHA | `plugin-catalog/README.md` 规则 2；`_SHA_RE` 校验 | 每次发版 = 一次 SHA bump PR |
| 4 | 支持 monorepo 子目录 | 条目字段 `subdir`；`install_identifier = f"{repo}#{subdir}"`（`plugin_catalog.py:122-124`） | **`HMP-plugin/plugin/` 不用改仓库结构** |
| 5 | 安装支持 5 种标识符 | `hermes plugins install <catalog名 \| Git URL \| owner/repo \| owner/repo#subdir \| file://本地包>`（`plugins_cmd_install.py:305-325, 615`） | 官网包 = `file://` 一等公民 |
| 6 | 升级三通道 | `check-updates`：① `update_url` feed yml ② git `ls-remote` ③ PyPI 探针（`plugins_updates.py:1-14`） | Git 装 → 自动走 ls-remote，零配置 |
| 7 | 无人值守自动更新 | `hermes plugins auto-update on`，gateway 按 `plugins.auto_update_check_hours` 周期执行，走同一套安全扫描（默认**关**） | 用户可自行开启；我们无法替他开 |

### 1.1 准入规则里最要命的三条

来自 `~/.hermes/hermes-agent/plugin-catalog/README.md`（11 条规则）：

- **规则 1 · 人工合并**：只能向 `hermes-agent` 仓库提 PR，维护者人审合并。**没有自助注册表，没有自动收录**。
- **规则 3 · 禁止自更新代码**：目录内的插件**不得**自行下载替换文件（in-app「检查更新」、签名包下载器、远程 `plugin.js` 加载器）。原文还给了出路：
  > *"Keep the updater in the standalone distribution if you want one; strip it from the catalog build."*
  → **这就是「目录版」与「官网独立版」必须分叉的官方依据。**
- **规则 7 · security scan**：`dangerous` 直接失败；`caution` 只警告、审阅者人工读。我们的 `tunnel_service` 命中就是 caution。

---

## 2. 五条渠道逐一分析

### 渠道 A · 官方策展目录（Marketplace）— **主渠道**

**用户操作**：桌面端「技能与工具 → 插件」里搜 `companion`，或
```bash
hermes plugins install hermes-mobile-partner
```

**我们做什么**：向 `NousResearch/hermes-agent` 提 PR，新增
`plugin-catalog/hermes-mobile-partner.yaml`（草稿已在 `catalog/hermes-mobile-partner.yaml`）。

**升级**：改 pin SHA → 新 PR → 合入 → 用户 `hermes plugins update hermes-mobile-partner`。

| 维度 | 评价 |
|---|---|
| 用户摩擦 | **最低**（搜索即得，无需知道 GitHub） |
| 升级能力 | 中（要等我们提 PR + 维护者合并，通常数天） |
| 可控性 | 中（pin 的是 SHA，用户拿到的是我们指定提交） |
| 审核风险 | 中（`tunnel_service` caution 会被 reviewer 逐条读，需在 PR 里主动解释） |
| 前置条件 | `requires_hermes >= 0.23`；桌面插件不得越出 SDK 面（我们已过 `desktop surface` 检查） |

**关键约束**：进了目录就**不能**在 `plugin.yaml` 写 `update_url` 自更新 feed ——
规则 3 明确禁止，且用户会绕过审核拿到未审代码。

---

### 渠道 B · Git 直装（`owner/repo#subdir`）— **保底渠道，今天就能用**

```bash
hermes plugins install yelter666/HMP-plugin#plugin
# 或钉死提交
hermes plugins install https://github.com/yelter666/HMP-plugin#plugin --ref <40位SHA>
```

README 里已经写了这条路径（`README.md:47`），且 `#subdir` 语法经源码确认（`plugins_cmd_install.py:322-325`）。

**升级**：装完后是「tracked git install」，`hermes plugins check-updates` 用 `git ls-remote` 比对
`main` 的 HEAD，`hermes plugins update` 拉取。**零额外基建**。

| 维度 | 评价 |
|---|---|
| 用户摩擦 | 低（一条命令，但要会开终端 / 或让桌面 Hermes 自己执行） |
| 升级能力 | **高**（推 `main` 即生效，无需等审核） |
| 可控性 | 低（跟 `main` 走，用户可能拿到未充分验证的提交） |
| 审核风险 | 无（不经过目录） |
| 风险 | 跟 `main` 升级意味着**没有 SHA 钉死保护**，建议文档引导用户用 `--ref` 固定 |

#### B.1 桌面端「从 Git 安装」对话框的裸地址陷阱（2026-12-08 实测）

用户在桌面端点「从 Git 安装」时，最自然的动作是粘
`https://github.com/yelter666/HMP-plugin`，然后收到
`No agent or desktop plugin artifacts found in this repository.`

根因（读源码 + 跑真实函数确认，不是猜）：`apps/desktop/electron/desktop-plugin-install.ts`
的 `probePluginRepo()` 解析标识符后，把 **`pluginRoot`（= clone 根目录，或 `#subdir` 指定的目录）**
交给 `detectPluginComponents()`，只在**那一层**找 `plugin.yaml` / `plugin.js` / `desktop/plugin.js`。
本包的清单在 `plugin/` 子目录，根目录只有 `docs/ services/ tools/ scripts/ catalog/`，
于是 `agent=false, desktop=false` → 报错。

用真实模块（`tsx` 直接 import 该 .ts）跑四种写法的结果：

| 输入 | `resolvePluginGitUrl` | `probePluginRepo` | 安装结果 |
|---|---|---|---|
| `https://github.com/yelter666/HMP-plugin` | `subdir: null` | ❌ 上述报错 | — |
| `https://github.com/yelter666/HMP-plugin#plugin` | `subdir: "plugin"` | ✅ agent+desktop，sha 取到 HEAD | ✅ 落到 `desktop-plugins/hermes-mobile-partner/plugin.js`（46,957 B） |
| `https://github.com/yelter666/HMP-plugin/tree/main/plugin` | `subdir: "plugin"` | ✅ 同上 | ✅ 同上 |
| `yelter666/HMP-plugin/plugin` | `subdir: "plugin"` | ✅ 同上 | ✅ 同上 |

结论与取舍：

- **不改包布局**。官方策展目录里 2,685 条有 846 条（31.5%）同样靠 `subdir` 定位包，
  子目录包是生态里的常态；为了一条裸地址把 `plugin/` 拆到仓库根，代价是
  `#plugin` 立刻失效（已装的用户 `update` 会报「子目录不存在」）、
  提示词 / README / catalog / CI / 安装脚本全要跟着改，收益不成正比。
- **把引导写到位**：README 首屏给了三种可粘写法，并说明裸地址为什么失败；
  桌面端对话框自带「查看仓库 ↗」，用户点进去第一屏就能看到正确写法。
- 若将来确实要求「裸地址也能装」，唯一的正解是**把包挪到仓库根**
  （`plugin.yaml` + `desktop/` + `dashboard/` + `core/` 上移），届时必须
  同步：应用内提示词、README、catalog `subdir`、CI `working-directory`、
  `scripts/install-plugin.sh` 的 `$SRC_ROOT/plugin` 路径，并通知已装用户
  `--force` 重装一次。**触发条件**：对外分发开始面向非技术用户，且
  他们普遍先试对话框而不是照提示词执行。


---

### 渠道 C · 官网下载插件包 → `file://` 安装 — **兜底渠道**

```bash
# 用户下载 hermes-mobile-partner-0.1.9.zip 解压后：
hermes plugins install file:///Users/<user>/Downloads/hermes-mobile-partner-0.1.9
```

源码确认支持：`source = "catalog" if catalog_name else ("local" if identifier.startswith("file://") else "url")`（`plugins_cmd_install.py:615`）。

| 维度 | 评价 |
|---|---|
| 用户摩擦 | **最高**（下载 → 解压 → 找路径 → 敲命令） |
| 升级能力 | **无**（本地包没有 origin，`check-updates` 归为 manual/unupdatable） |
| 可控性 | 最高（我们发什么用户装什么） |
| 适用场景 | 内网隔离、无法访问 GitHub、需要长期冻结版本的政企环境 |
| 建议 | **不做主推**，只在官网放「离线安装包」入口，并配 `scripts/install-plugin.sh` |

**为什么不做主渠道**：官网包一旦成为主路径，我们就要自己承担「检查更新 / 通知用户 /
重新下载」的全部体验成本，而这正是 Hermes 已经替我们做完的事。且规则 3 的措辞
（"Keep the updater in the standalone distribution"）说明官方**预期**独立分发版自带更新器 ——
但那意味着我们要自己造一套更新基建，性价比很低。

---

### 渠道 D · 应用内引导（把提示词丢给桌面 Hermes）— **兜底引导，已有实现**

`PairingView.installPrompt` 已经实现了这段文案：用户复制 → 粘到桌面 Hermes →
桌面 Hermes 自己完成「安装插件 → 开桌面开关 → 出码」。

```text
请帮我在 Hermes 桌面端安装并配置「Hermes移动伴侣」插件…
1) 安装或更新插件 hermes-mobile-partner（若已存在则升级到最新版）；
2) 在「技能与工具 → 插件」里打开「Hermes移动伴侣」的「桌面」开关；
3) 打开它的插件面板，连接方式选「局域网」，点开始；
```

| 维度 | 评价 |
|---|---|
| 用户摩擦 | 低（复制粘贴） |
| 依赖 | 桌面 Hermes 有联网 + 会执行 `hermes plugins install` |
| 价值 | **兜底**：用户找不到插件时的自救路径；也是新用户首装的最低门槛引导 |
| 待优化 | 文案里应带上具体安装命令（`hermes plugins install yelter666/HMP-plugin#plugin`），避免模型自己猜来源 |

---

### 渠道 E · Hermes Pack（插件集）— **暂不需要**

`hermes plugins pack` 可以把一组插件钉到精确 SHA，导出单个 YAML，支持从**文件路径或 https URL** 安装。

| 维度 | 评价 |
|---|---|
| 适用 | 我们只有一个插件，pack 的「批量」价值为零 |
| 未来 | 若将来出「移动伴侣 + 隧道服务 + 看板」三件套，可用 pack 一键装齐 |
| 结论 | **本期不做**，留作扩展位 |

---

## 3. 渠道对比总表

| 渠道 | 用户摩擦 | 升级能力 | 可控性 | 审核 | 基建成本 | 定位 |
|---|---|---|---|---|---|---|
| **A 官方目录** | ★☆☆☆☆ 最低 | ★★★☆☆ 中（等 PR） | ★★★☆☆ 中 | 需 PR 人审 | 低（提 PR） | 备用（契约稳定后再上） |
| **B Git 直装** | ★★☆☆☆ 低 | ★★★★★ 高（推 main 即生效） | ★★☆☆☆ 低 | 无 | **零** | **主（已启用）** |
| C 官网包 `file://` | ★★★★★ 最高 | ☆☆☆☆☆ 无 | ★★★★★ 最高 | 无 | 中（打包+发版页） | 暂不做 |
| D 应用内引导 | ★★☆☆☆ 低 | 跟随 B | — | — | **零（已实现）** | **主（已启用）** |
| E Pack | — | — | — | — | 低 | 暂不用 |

---

## 4. 升级机制：三条路怎么让用户拿到新版

| 安装来源 | `check-updates` 判定方式 | `update` 行为 | 我们的发版动作 |
|---|---|---|---|
| 目录（A） | 比对目录条目的 pin SHA | 重新 clone 到新 SHA | 提 SHA-bump PR → 合并 |
| Git（B） | `git ls-remote <repo> HEAD` | `git pull` 到新 HEAD | 推 `main`（无需 PR） |
| 官网包（C） | 归为 manual，**不可查** | 不支持 | 重发 zip + 通知用户手动换 |
| 带 `update_url` feed | 拉 https feed yml 比对 `version` | 按 feed 的 `artifacts.git` 拉取 | 更新官网 feed yml |

### 4.1 `update_url` feed 契约（若将来做官网自更新）

源码 `parse_feed_yml()` 文档串给出的形状（electron-updater 派生）：

```yaml
version: 0.1.9
released: 2026-12-08
min_hermes: ">=0.23"
artifacts:
  git: https://github.com/yelter666/HMP-plugin
  bundle: https://www.szhongchen.cn/download/hermes-mobile-partner-0.1.9.zip
  bundle_sha256: <64位 hex>
notes_url: https://www.szhongchen.cn/hermes-mobile-partner/changelog
```

硬约束（源码强制）：
- 必须是 **`https://`**，`http://` / `file://` / `ftp://` 在**安装时、信任时、拉取时**三处都会被拒；
- 重定向也必须 https；
- `update_url` 一旦与安装时记录的 tag 不一致 → **拒绝拉取**并标记 NEEDS-FIXING（防中间人换源）；
- 换 `update_url` 需要用户执行 `hermes plugins trust-update-url <name>` 显式确认。

**但注意**：这条路线与渠道 A 互斥（目录规则 3）。若走 A，就别写 `update_url`。

---

## 5. 落地路线（B + D）

### 已完成
1. **B 渠道可用**：`hermes plugins install yelter666/HMP-plugin#plugin` 经源码确认走 `#subdir` 分支，安装后是 tracked git install，`check-updates` 用 `git ls-remote` 比对 `main`。
2. **D 渠道写死命令**：`PairingView.installPrompt` 第 1 条已改为
   `hermes plugins install yelter666/HMP-plugin#plugin`（+ 已装则 `hermes plugins update hermes-mobile-partner`），
   桌面端 Hermes 拿到就能直接执行，不必去市场里搜一个搜不到的名字。
3. **排障卡同步**：启动页「找不到插件？」把原来的 `~/.hermes/plugins/hermes-mobile-partner` 目录提示换成可执行的安装命令。
4. **握手版本闸门**：App 读桥 `/health` 的 `version`，低于 `PluginVersion.minimum`（0.1.9）直接拒绝配对并提示升级，
   避免「旧桥 + 新 App」静默不兼容。

### 发版流程（每次改插件都走这条）
```bash
# 1. 改代码，跑测试
cd plugin/core && python3 -m pytest tests -q --basetemp=/tmp/hmp-pytest
# 2. 自检门禁
hermes plugins validate plugin/
# 3. bump 版本（三处对齐：plugin.yaml / __init__.py / dashboard/manifest.json）
# 4. 提交并推送
git commit -am "feat(...): ..." && git push origin main
# 5. 用户侧升级（推 main 后即生效）
hermes plugins update hermes-mobile-partner
```
> 若某次改了 App 依赖的桥契约（新 RPC、新语义），必须同时抬 `PluginVersion.minimum`，
> 并在第 6 节兼容矩阵里加一行。

### 未来再考虑（触发条件明确，不主动做）
- **A 目录**：插件契约连续两个版本无破坏性变更、发版频率降到月度以下时，把 `catalog/hermes-mobile-partner.yaml` 提 PR。
- **C 官网包**：出现「内网隔离 / 无法访问 GitHub」的真实用户需求时再做。

---

## 6. 版本兼容矩阵

| App（iOS） | 插件 | Hermes | 契约变更 | 说明 |
|---|---|---|---|---|
| 0.6.x | **0.3.0** | ≥ 0.23 | 放行 `session.mutate`（仅 `operation=model` 子集，供切换当前会话模型） | 手机端模型胶囊此前只写「下一次新建任务」的默认值，对当前对话没有下发路径；本次桥放行网关的 `session.mutate`，并把可执行范围收窄到「改会话模型」：`operation` 只接受 `model`（`delete`/`reset`/`import`/`branch`/`editor_mcp` 等一律本地 `BRIDGE_BAD_ARG`），`payload` 只保留网关 `_parse_model` 的封闭键集 `model`/`provider`/`confirm`/`reasoning`（`api_key`/`base_url` 等被剥），`expected_revision` 与 `expected_generation` 必须是整数、`request_id` 非空，`profile` 走与其它会话方法相同的形状校验。成功/延迟（运行中下一回合生效）/需确认/围栏冲突的回执均为网关原生结构，桥不改写。0.6.1 起 App 抬 `PluginVersion.minimum` 到 0.3.0，旧桥握手提示升级；已配对设备若桥仍是旧版，App 切模型时会提示更新插件而非误报成功 |
| 0.6.x | **0.2.9** | ≥ 0.23 | 无（性能优化 + 插件更名，向后兼容） | 桥把慢本地方法（`desktop.*` REST 代发、`session.delete`、`workspace.*` 文件 IO）移出手机→上游读循环，改由后台线程（上限 8）应答——一条慢请求不再堵住同一连接上后续的帧；`desktop.profiles` / `desktop.market` / `desktop.routines` / `desktop.profile` / `desktop.library` 里互不依赖的只读 GET 改为并发发出（智能体详情 10 个往返→1 个、Hermes Market 5 个→1 个、资源库每会话各一次→1 批），每请求仍各自取票，返回字段与错误语义不变；REST 请求 User-Agent 跟随包版本。另含：插件注册名统一为 `hermes-mobile-partner`、默认设备上限 5（第 6 台挤掉最久未活跃）、远程隧道状态误报修复（命名隧道不因 25s 未注册就被杀、运行时按 HERMES_HOME 复用）。旧 App 无需改动，不抬 `PluginVersion.minimum` |
| 0.6.x | **0.2.8** | ≥ 0.23 | 扩展 `desktop.*` 并透传 profile（多智能体会话作用域） | 智能体栏目补齐写操作（`desktop.profile.create/update/delete/skill/toolset`，改名改色经短 WS `profiles.configure`）；例行任务新增 `desktop.routine.update`（`PUT /api/cron/jobs/{id}?profile=`），任务行透出 `live`/`no_agent`/`script`/`catch_up`/`context_from`；**profile 透传**：`session.create/resume/history/events.since/prompt.submit/interrupt/close/delete` 与 `session.list` 放行并校验 `profile`（`^[a-z0-9][a-z0-9_-]{0,47}$`），票据按 profile 取值，REST 删除 GET/DELETE 同作用域；新增 `desktop.sessions`（`GET /api/sessions?profile=&order=recent`，过滤 archived/hidden）——上游 WS `session.list {scope:"stored", profile}` 对非默认 profile 恒空，只能走 REST。旧 App 忽略新方法；0.6.0 起 App 抬 `PluginVersion.minimum` 到 0.2.8，旧桥握手直接提示升级 |
| 0.5.x | **0.2.7** | ≥ 0.23 | 新增桥自持 `desktop.*` JSON-RPC（智能体 / Hermes Market / 资源库 / 例行任务） | 桥用一次性 `native-http` 票据代发网关 REST：`desktop.profiles`（`/api/profiles*`、SOUL）、`desktop.market`（dashboard 插件、技能、技能中心、MCP，含 `market.search/toggle/install/uninstall`）、`desktop.library`（聚合最近会话消息产物并经 `workspace.list_artifacts` 核验）、`desktop.routines`（cron jobs / blueprints / runs / 暂停·恢复·触发·取消·删除·新建）。旧 App 忽略；0.5.0 起 App 抬 `PluginVersion.minimum` 到 0.2.7，旧桥握手直接提示升级 |
| 1.0.x | **0.2.6** | ≥ 0.23 | 无（面板提示补齐） | 远程卡片在「没有开通凭据」时不再静默只给临时地址：`/status` 的 `tunnel` 增加 `provision_blocked`（明确缺哪个键、写进哪个文件），面板据此显示「配置开通凭据」入口，点一下就能看到后端给出的缺失项。`can_provision` 收紧为与 `provisioner_from()` 同条件（只有 CF API Token、没有 Account ID 不再算可开通）。仅增字段与文案，旧客户端忽略 |
| 1.0.x | **0.2.5** | ≥ 0.23 | 无（纯加固，面板出码恢复） | 补 `plugin/__init__.py`：新版 Hermes 的目录插件加载器要求 `plugin.yaml` 同级有 `__init__.py` + `register(ctx)`，缺失时插件整体加载失败、`/api/plugins/hermes-mobile-partner/*` 不再挂载，面板点「生成配对码」无反应。纯宿主适配，无 RPC、无握手、无配对语义变化；旧宿主忽略该文件 |
| 1.0.x | **0.2.4** | ≥ 0.23 | 无（新增可选 `stream.replay`，向后兼容） | 桥为每台设备留最近 240 帧 / 512 KB / 5 分钟（`buffers.py`），重连后手机用 `stream.replay`（参数同上游 `events.since`：`last_sequence` + `replay_epoch`）取回漏掉的增量；有在途 `prompt.submit` 时手机断开不再立刻关上游（宽限期 60s），避免网关把「客户端消失」当中止。旧 App 不调新方法即可，无需重新配对；旧桥不回该方法，App 静默回退 `events.since` |
| 1.0.x | 0.2.3 | ≥ 0.23 | 无（诊断增强，向后兼容） | `/health` 新增可选的 `degraded`（主机自报的降级码）与 `/status`/诊断里的 `recent_links`、`close_stats`；旧 App 忽略新字段即可，无需重新配对 |
| 1.0.x | 0.2.2 | ≥ 0.23 | 无（删除代发补齐上游必填项） | `session.delete` REST 代发补 `expected_generation`：上游 `SessionRuntimeRepository.mutate` 对 delete 必填该项，缺失判 `invalid_params`（此前只有不存在的 id 走 404 幂等短路，测试漏网） |
| 1.0.x | 0.2.1 | ≥ 0.23 | 无（纯加固） | 隧道 stdout 由守护线程持续排空（修复 64KB 管道缓冲写满后 cloudflared 阻塞导致的隧道假死）；无新 RPC、无握手变化 |
| 1.0.x | 0.2.0 | ≥ 0.23 | `session.delete` 改走桥 REST 代发（canonical 无此 RPC）；`llm.oneshot` 放行供提示词增强 | 旧桥（≤0.1.9）上删任务报 `unknown method`、增强静默回退本地改写；App 已抬 `PluginVersion.minimum` 拒绝旧桥配对 |
| 1.0.x | 0.1.9 | ≥ 0.23 | `workspace.mkdir` / `workspace.put` | 新建任务页上传附件、建工作区文件夹 |
| 1.0.x | 0.1.8 | ≥ 0.23 | 配对码手动出码、TTL 180s、设备去重 | 旧桥不认 `client_id`，会导致同设备重复列表 |
| 0.9.x | ≤ 0.1.7 | ≥ 0.23 | 自动出码、TTL 300s | **不兼容**：新 App 期望手动出码，旧桥会自动弹码 |

> **兼容策略**：`plugin.yaml` 的 `requires_hermes` 卡的是 Hermes 版本，卡不住 App 版本。
> App 侧应在握手时读桥 `/health` 的 `version`，低于最低要求就提示「桌面插件需升级」，
> 而不是让用户对着不工作的面板猜。**（当前 App 未做此校验 —— 待办）**

---

## 7. 待办清单

- [x] `catalog/hermes-mobile-partner.yaml` pin 到 0.1.9（**保留备用，本期不提交 PR**）
- [x] App 握手校验桥 `version` 下限（`PluginVersion.minimum = 0.1.9`），低于则拒绝配对并提示升级
- [x] App 启动页「找不到插件？」与提示词补上 `hermes plugins install yelter666/HMP-plugin#plugin`
- [x] 启动页布局：说明窗口外固定、窗口内滚动
- [ ] 每次改桥契约时同步抬 `PluginVersion.minimum` 并更新第 6 节兼容矩阵
- [ ] （条件触发）契约稳定后再提目录 PR

---

## 附：常用命令速查

```bash
# 装（Git 子目录）
hermes plugins install yelter666/HMP-plugin#plugin

# 装（钉死提交，最安全）
hermes plugins install https://github.com/yelter666/HMP-plugin#plugin --ref <40位SHA>

# 装（官网离线包）
hermes plugins install file:///path/to/hermes-mobile-partner-0.1.9

# 查更新 / 升级
hermes plugins check-updates
hermes plugins update hermes-mobile-partner

# 开无人值守自动更新
hermes plugins auto-update on

# 上架前自检（CI 门禁）
hermes plugins validate plugin/
```
