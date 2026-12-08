# Hermes移动伴侣 —— 插件分发与升级方案

> 定稿日期：2026-12-08 ｜ 基线版本：插件 0.1.9 / App 1.0 ｜ 依据：本机 Hermes `0.23.2` 实测
>
> 本文所有结论都来自**实测**（`hermes plugins --help` / `validate` / `plugin_catalog.py` /
> `plugins_updates.py` / `plugin-catalog/README.md`），不是推测。凡未实测的都标了「待验证」。

---

## 0. 结论先行

| 问题 | 结论 |
|---|---|
| 有没有官方插件市场？ | **有**，是策展目录（curated catalog），当前 **2917 条**，Desktop 端有 `/marketplace` 页面 |
| 我们能不能上？ | **能**。`hermes plugins validate` 已判定 `Validation passed`（仅 security scan 为 caution 级，非 dangerous） |
| 上架后怎么升级？ | **只能靠向 `hermes-agent` 提 SHA-bump PR**，目录明令禁止插件自带自更新器 |
| 要不要官网发插件包？ | **要，但定位为兜底渠道**（内网 / 无法访问 GitHub / 需要固定版本的场景），不是主渠道 |
| 主推荐路径 | **目录上架（主） + Git 直装（保底，已可用） + 应用内引导（兜底）** |

一句话：**别再走「下载 zip 丢给用户装」这条路做主渠道** —— Hermes 已经把
「目录 → `hermes plugins install` → `hermes plugins update`」做成了完整闭环，
我们只要把条目提进去，用户升级就是一条命令（或桌面端一个按钮）。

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
hermes plugins install hermes-companion
```

**我们做什么**：向 `NousResearch/hermes-agent` 提 PR，新增
`plugin-catalog/hermes-companion.yaml`（草稿已在 `catalog/hermes-companion.yaml`）。

**升级**：改 pin SHA → 新 PR → 合入 → 用户 `hermes plugins update hermes-companion`。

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

---

### 渠道 C · 官网下载插件包 → `file://` 安装 — **兜底渠道**

```bash
# 用户下载 hermes-companion-0.1.9.zip 解压后：
hermes plugins install file:///Users/<user>/Downloads/hermes-companion-0.1.9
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
1) 安装或更新插件 hermes-companion（若已存在则升级到最新版）；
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
| **A 官方目录** | ★☆☆☆☆ 最低 | ★★★☆☆ 中（等 PR） | ★★★☆☆ 中 | 需 PR 人审 | 低（提 PR） | **主** |
| **B Git 直装** | ★★☆☆☆ 低 | ★★★★★ 高（推 main 即生效） | ★★☆☆☆ 低 | 无 | **零** | **保底（已可用）** |
| C 官网包 `file://` | ★★★★★ 最高 | ☆☆☆☆☆ 无 | ★★★★★ 最高 | 无 | 中（打包+发版页） | 兜底 |
| D 应用内引导 | ★★☆☆☆ 低 | 跟随 A/B | — | — | **零（已有）** | 兜底引导 |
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
  bundle: https://www.szhongchen.cn/download/hermes-companion-0.1.9.zip
  bundle_sha256: <64位 hex>
notes_url: https://www.szhongchen.cn/hermes-companion/changelog
```

硬约束（源码强制）：
- 必须是 **`https://`**，`http://` / `file://` / `ftp://` 在**安装时、信任时、拉取时**三处都会被拒；
- 重定向也必须 https；
- `update_url` 一旦与安装时记录的 tag 不一致 → **拒绝拉取**并标记 NEEDS-FIXING（防中间人换源）；
- 换 `update_url` 需要用户执行 `hermes plugins trust-update-url <name>` 显式确认。

**但注意**：这条路线与渠道 A 互斥（目录规则 3）。若走 A，就别写 `update_url`。

---

## 5. 推荐路线图

### 阶段 1（本周，零审核依赖）— 把 B 与 D 打磨到能自助
1. README / 应用内文案统一给出一条命令：
   `hermes plugins install yelter666/HMP-plugin#plugin`
2. 发版流程固化为：`bump plugin.yaml version` → `commit` → `tag` → 更新 `catalog/*.yaml` 的 `sha`。
3. 在 App 的「找不到插件？」排障卡里补上这条命令（当前只有目录路径提示）。

### 阶段 2（下一个稳定版）— 提 PR 进目录（渠道 A）
1. `hermes plugins validate plugin/` 必须保持 `Validation passed`（已达成）。
2. 把 `catalog/hermes-companion.yaml` 的 `sha` 换成准备发布的 40 位提交、`version` 对齐。
3. 向 `NousResearch/hermes-agent` 提 PR，PR 描述里**主动解释** `tunnel_service` caution：
   插件在远程模式下会 spawn `cloudflared`（named tunnel 用 `TUNNEL_TOKEN`，quick tunnel 用 `--url`），
   这是功能必需，不是隐蔽外联。
4. 合入后，`hermes plugins search companion` 即可返回我们（目前同类为 0 条，是空白品类）。

### 阶段 3（有企业/离线需求时）— 官网包（渠道 C）
1. 官网（www.szhongchen.cn）出「离线安装包」页，提供 zip + `sha256` + `scripts/install-plugin.sh`。
2. 明确标注：离线包**不支持自动更新**，升级需重新下载。

---

## 6. 版本兼容矩阵

| App（iOS） | 插件 | Hermes | 契约变更 | 说明 |
|---|---|---|---|---|
| 1.0.x | 0.1.9 | ≥ 0.23 | `workspace.mkdir` / `workspace.put` | 新建任务页上传附件、建工作区文件夹 |
| 1.0.x | 0.1.8 | ≥ 0.23 | 配对码手动出码、TTL 180s、设备去重 | 旧桥不认 `client_id`，会导致同设备重复列表 |
| 0.9.x | ≤ 0.1.7 | ≥ 0.23 | 自动出码、TTL 300s | **不兼容**：新 App 期望手动出码，旧桥会自动弹码 |

> **兼容策略**：`plugin.yaml` 的 `requires_hermes` 卡的是 Hermes 版本，卡不住 App 版本。
> App 侧应在握手时读桥 `/health` 的 `version`，低于最低要求就提示「桌面插件需升级」，
> 而不是让用户对着不工作的面板猜。**（当前 App 未做此校验 —— 待办）**

---

## 7. 待办清单

- [ ] 把 `catalog/hermes-companion.yaml` 的 `version` 更新为 `0.1.9`、`sha` 更新为发布提交
- [ ] App 侧握手校验桥 `version` 下限，低于则提示升级（当前缺失）
- [ ] App「找不到插件？」排障卡补上 `hermes plugins install yelter666/HMP-plugin#plugin`
- [ ] 向 `NousResearch/hermes-agent` 提目录 PR（阶段 2）
- [ ] 官网离线包页（阶段 3，按需）

---

## 附：常用命令速查

```bash
# 装（Git 子目录）
hermes plugins install yelter666/HMP-plugin#plugin

# 装（钉死提交，最安全）
hermes plugins install https://github.com/yelter666/HMP-plugin#plugin --ref <40位SHA>

# 装（官网离线包）
hermes plugins install file:///path/to/hermes-companion-0.1.9

# 查更新 / 升级
hermes plugins check-updates
hermes plugins update hermes-companion

# 开无人值守自动更新
hermes plugins auto-update on

# 上架前自检（CI 门禁）
hermes plugins validate plugin/
```
