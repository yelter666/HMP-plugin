# hermes-tunnel-enroll — 固定地址开通服务（Cloudflare Worker）

给每台装「Hermes移动伴侣」插件的桌面机器签发一个**固定地址**：

```
https://hermes-8f3a91c2d4.aimobile.top
```

用户全程**不需要 Cloudflare 账号**：插件向本 Worker 出示一枚 enroll 凭证，换回
「子域 + tunnelId + tunnel token」三件套，落在本机 `$HERMES_HOME/companion/tunnel-named.json`
（0600），再由 cloudflared 用 `TUNNEL_TOKEN` 起 remotely-managed 命名隧道。

## 与 DSH 的隔离（硬约束）

DSH Mobile 的固定地址服务跑在同一账号同一个 zone（`aimobile.top`）上，本服务**不得**与它共用任何运行实体：

| 项 | DSH | 本服务（Hermes） |
| --- | --- | --- |
| Worker 名 | `dsh-tunnel-enroll` | `hermes-tunnel-enroll` |
| 对外路由 | `enroll.aimobile.top` | `hermes-enroll.aimobile.top` |
| 子域前缀 | `dsh-` | `hermes-` |
| 隧道记录名 | `dsh-xxxxxxxxxx` | `hermes-xxxxxxxxxx` |
| `ENROLL_TOKENS` | 各自一枚 | 各自一枚 |
| `CF_API_TOKEN` | 建议单独签发 | 建议单独签发 |

因此：本服务**拒绝**任何不以 `hermes-` 开头的子域请求（`test/enroll-worker.mjs` 有专门断言），
两边签发的域名与隧道记录名在 Cloudflare 侧天然不相撞。唯一共享的是 zone 本身——
这是域名归属决定的，无法也不应该拆开。

## 合约

```
POST /v1/tunnel
Authorization: Bearer <enrollToken>
Content-Type: application/json

{ "hostId": "host_8f3a91c2d4", "port": 3181, "subdomain": "hermes-8f3a91c2d4" | null }

200 → { "hostname": "hermes-8f3a91c2d4.aimobile.top", "tunnelId": "…", "token": "eyJ…" }
4xx/5xx → { "message": "…" }
```

`subdomain` 传 `null` 表示首次开通：服务端用 `crypto.randomUUID()` 生成 `hermes-<10hex>`，
主机侧把它缓存进状态文件，之后每次带回来即幂等复用（不重建隧道、不改域名，只重写 ingress 端口）。

插件侧对应实现：`plugin/core/hermes_companion/provision.py` 的 `HostedProvisioner`。

## 幂等语义

* tunnel 按 `name` 查找复用，绝不重建；发现同名**本地管理型**隧道（旧 credentialsFile 形态）会自动
  删旧建新（同名），删不掉（有活跃连接）则返回 409，让用户先停本机 cloudflared。
* ingress 每次重写——端口顺延（3181→3182）必须跟随。
* DNS CNAME 已存在且指向正确则跳过；指向错了才 PUT。
* ingress 末条固定 `http_status:404`（Cloudflare 硬要求）。

## 部署 runbook

前置：`npx wrangler` 可用，且 API Token 具备 `Account.Tunnel:Edit`、`Zone.DNS:Edit`、
`Workers Scripts:Edit`（自定义域还需 `Workers Custom Domains`/`Zone.DNS:Edit`）。

```bash
cd services/tunnel-enroll-hermes

# 1) 本地零网络自测（不开 Cloudflare 账号也能跑）
npm test

# 2) 部署（token 走环境变量，不落盘）
export CLOUDFLARE_API_TOKEN=...
export CLOUDFLARE_ACCOUNT_ID=bb53f02d73b7b0722fca9cbe23bdf10f
npx wrangler deploy        # 会一并创建 hermes-enroll.aimobile.top 的自定义域

# 3) 灌 secret（不写进 wrangler.toml，不落仓库）
echo "tokenA,tokenB" | npx wrangler secret put ENROLL_TOKENS
echo "$CLOUDFLARE_API_TOKEN" | npx wrangler secret put CF_API_TOKEN

# 4) 冒烟
curl -s https://hermes-enroll.aimobile.top/health
# → {"ok":true,"service":"hermes-tunnel-enroll","prefix":"hermes"}
```

**2026-12-06 已部署**：Worker `hermes-tunnel-enroll` + 自定义域 `hermes-enroll.aimobile.top`，
两枚 secret 已灌。本机固定地址为 `https://hermes-2ec2f3c918.aimobile.top`。

## 主机侧配置

在桌面机的 `$HERMES_HOME/companion/cloudflare.env` 写：

```
HERMES_ENROLL_TOKEN=<与 Worker 的 ENROLL_TOKENS 里某一枚相同>
```

其余键都有默认值（`HERMES_TUNNEL_ENROLL_URL=https://hermes-enroll.aimobile.top`、
`HERMES_TUNNEL_BASE_DOMAIN=aimobile.top`、`HERMES_TUNNEL_PREFIX=hermes`），无需填写。

文件权限必须是 0600——插件 `load_secrets()` 会读，但不会替你改权限。

不想用 hosted 分发时，也可以让主机直连 Cloudflare API（自己管 token）：
在同一个文件里改填 `HERMES_CF_API_TOKEN` / `HERMES_CF_ACCOUNT_ID` / `HERMES_CF_ZONE_ID`，
`provisioner_from()` 会优先选 `CloudflareProvisioner`。**两条路只跑一条**，hosted 优先。

## 安全边界

* zone 级 API Token 只在 Worker secret 里；插件主机接触不到。
* 主机只落一份 0600 状态文件，泄露影响单台机器（可删隧道重置）。
* Worker 绝不透传客户端给的域名：hostname 一律 `PREFIX + label + BASE_DOMAIN` 拼出；
  主机侧还会对返回的 hostname 再校验一遍（必须 `.aimobile.top` 结尾且非多级）。
* enroll 凭证是分发凭据（可随插件内置）：泄露后果只是「别人能在你的域名下开自己的隧道」，
  靠限速（20 次/小时/token，isolate 内 best-effort）+ 换 `ENROLL_TOKENS` 撤销兜底。
  硬限速请额外在 Cloudflare WAF 上对本路由配 rate limit 规则。
* 隧道入口到插件桥的请求会带 `CF-Connecting-IP` / `CF-Ray` / `CF-Visitor` / `CF-IPCountry`，
  插件用 `provision.is_edge_request()` 判「非本机」并拒掉 `/start`、`/stop`、`/pairing` 等
  控制类接口——固定地址只开放数据面，不开放控制面。
* **UA 是硬约束**：`aimobile.top` 的浏览器完整性检查会拦默认 UA `Python-urllib/3.x`
  （`403 error code: 1010`）。实测：同一枚 enroll 凭证，`curl` → 200，裸 urllib → 403，
  iPhone Safari / URLSession UA → 200。所以 `provision.py` 固定发
  `Hermes-Companion/<version>`；换域名或换 WAF 策略时要么沿用这个 UA，要么给该路由开例外。
  这也意味着**任何第三方用裸 python-urllib 调本服务都会被挡**——插件是唯一客户端，可以接受。

## 测试覆盖

`npm test` 共 28 条断言，零网络：

* health / 404 端点；
* token 校验、端口校验、子域前缀校验（含**拒绝 `dsh-` 前缀**）、长度校验；
* 开通全链路 4 次 CF 调用的形状与响应三件套；
* 幂等（重复开通不重建 tunnel、DNS 不重写）与端口顺延（只重写 ingress）；
* 本地管理型同名隧道自动迁移、迁移被拒 409；
* 首次开通随机子域格式；
* 限速 429；
* 缺 `CF_API_TOKEN` / 多账号无 `ACCOUNT_ID` 的明确报错。
