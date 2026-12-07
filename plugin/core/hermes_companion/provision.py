"""固定地址开通：给本机分配一个「每机一个命名隧道 + 派生子域」。

形制照 DSH Mobile 的固定地址方案（`docs/product/DSH-mobile_固定地址开通方案.md`），
但**与它完全隔离**：独立子域前缀 `hermes-`、独立 Worker（`hermes-enroll.aimobile.top`）、
独立 API Token、独立状态文件，互不影响。

两条开通路径，共用同一份状态文件与同一个对外语义：

- `hosted`：POST `{endpoint}/v1/tunnel`，带 enroll 凭证。zone 级 API Token 只在 Worker
  的 secret 里，本机永远拿不到——这是产品形态。
- `cloudflare`：本机直接用 account + zone token 调 4 个 API。自托管 / 调试形态。

三件套的职责边界（泄露后果按最坏情况写）：

| 物件 | 存放 | 泄露后果 |
|---|---|---|
| zone API Token | Worker secret（hosted）或本机 0600 env（cloudflare） | 可接管整个 zone |
| tunnel token（`eyJ…`） | `$HERMES_HOME/companion/tunnel-named.json`（0600） | 可顶替本机隧道 |
| 子域 | 状态文件 + DNS CNAME | 公开信息，本来就要给手机 |

安全约束（与 DSH 一致，且这里的实现逐条落地）：
- tunnel token **不进 argv**（`ps` 可见），只走 `TUNNEL_TOKEN` 环境变量；
- tunnel token **不出现在** `/status`、`/tunnel`、诊断包与日志尾部（`redact` 覆盖 `eyJ…`）；
- 服务端返回的 hostname 必须落在 `base_domain` 之内，否则拒绝——服务端被攻陷也不能把手机引到别人的域名。
"""
from __future__ import annotations

import json
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

CF_API_BASE = "https://api.cloudflare.com/client/v4"
DEFAULT_BASE_DOMAIN = "aimobile.top"
DEFAULT_PREFIX = "hermes"
DEFAULT_ENROLL_URL = "https://hermes-enroll.aimobile.top"
# 固定 UA：Cloudflare 默认拦 `Python-urllib/*`（403 error code: 1010），
# 且不同版本行为一致才好排查，所以不带随机后缀。
USER_AGENT = "Hermes-Companion/0.1.1 (+https://github.com/yelter666/HMP-plugin)"

_LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{1,61}[a-z0-9])?$")
_LOCAL_MANAGED_DELETED_AT = "0001-01-01"
_TOKEN_RE = re.compile(r"eyJ[A-Za-z0-9._-]{10,}")


class ProvisionError(Exception):
    """开通失败。code 供面板分支，message 直接给人看（不含令牌）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def redact(text: str) -> str:
    """把形如 `eyJ…` 的隧道 token 从任何要外露的字符串里抹掉。"""
    return _TOKEN_RE.sub("eyJ…<redacted>", text or "")


# Cloudflare 边缘会加这几个头；本机回环请求不会有。
# 隧道把公网请求伪装成 127.0.0.1，管理面靠这个判据才分得清里外。
EDGE_HEADERS = ("CF-Connecting-IP", "CF-Ray", "CF-Visitor", "CF-IPCountry")


def is_edge_request(headers: Any) -> bool:
    """`headers` 只需支持 `.get()`（FastAPI 的 Headers 或普通 dict 均可）。

    普通 dict 的键是大小写敏感的，这里统一按小写比较：
    `cf-ray` / `CF-Ray` 都要能认出来。
    """
    try:
        present = {str(k).lower() for k, v in dict(headers).items() if v}
    except (TypeError, ValueError):
        try:
            return any(headers.get(name) for name in EDGE_HEADERS)
        except AttributeError:
            return False
    return any(name.lower() in present for name in EDGE_HEADERS)


# ── 状态文件 ────────────────────────────────────────────────────────────────

@dataclass
class TunnelRecord:
    hostname: str
    tunnel_id: str
    token: str
    provider: str            # hosted | cloudflare
    host_id: str
    port: int
    base_domain: str
    created_at: float = field(default_factory=time.time)

    def public(self) -> dict[str, Any]:
        """给面板/诊断看的视图：**没有 token**。"""
        return {
            "hostname": self.hostname,
            "url": f"https://{self.hostname}",
            "tunnel_id": self.tunnel_id,
            "provider": self.provider,
            "port": self.port,
            "created_at": self.created_at,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "hostname": self.hostname, "tunnel_id": self.tunnel_id,
            "token": self.token, "provider": self.provider,
            "host_id": self.host_id, "port": self.port,
            "base_domain": self.base_domain, "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TunnelRecord":
        return cls(
            hostname=str(raw.get("hostname") or ""),
            tunnel_id=str(raw.get("tunnel_id") or ""),
            token=str(raw.get("token") or ""),
            provider=str(raw.get("provider") or ""),
            host_id=str(raw.get("host_id") or ""),
            port=int(raw.get("port") or 0),
            base_domain=str(raw.get("base_domain") or ""),
            created_at=float(raw.get("created_at") or 0),
        )

    @property
    def url(self) -> str:
        return f"https://{self.hostname}"


def load_record(path: Path) -> TunnelRecord | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    rec = TunnelRecord.from_dict(raw)
    return rec if rec.hostname and rec.token else None


def save_record(path: Path, record: TunnelRecord) -> None:
    """原子写 + 0600：令牌落盘只允许本人读。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(record.to_dict(), fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
    finally:
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
    os.replace(tmp, path)


# ── 安装标识 → 子域 ─────────────────────────────────────────────────────────

def install_id(state_dir: Path) -> str:
    """一次分配、长期复用：`host_<10hex>`。

    子域由它派生，所以「状态文件丢了但隧道还在」时仍能按名字找回同一条隧道，
    不会平白多出一条、也不会换掉用户已经存下的地址。
    """
    path = state_dir / "install.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        hid = str(raw.get("host_id") or "")
        if hid:
            return hid
    except (OSError, ValueError):
        pass
    hid = f"host_{secrets.token_hex(5)}"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"host_id": hid, "created_at": time.time()}, fh)
    return hid


def subdomain_for(host_id: str, prefix: str = DEFAULT_PREFIX) -> str:
    """`host_8f3a91c2d4` → `hermes-8f3a91c2d4`（去掉 host_ 前缀，只留 10 位 hex）。"""
    suffix = host_id.split("_", 1)[-1].lower()
    suffix = re.sub(r"[^a-z0-9]", "", suffix)[:10] or secrets.token_hex(5)
    label = f"{prefix}-{suffix}"
    if not _LABEL_RE.match(label):
        raise ProvisionError("INVALID_SUBDOMAIN", f"子域不合法：{label}")
    return label


def ensure_within(hostname: str, base_domain: str) -> str:
    """越界校验：只接受 `.base_domain` 之内的一级子域。"""
    host = (hostname or "").strip().lower().rstrip(".")
    base = base_domain.strip().lower().lstrip(".")
    if not host or not base:
        raise ProvisionError("INVALID_HOSTNAME", "开通服务未返回可用域名")
    if not host.endswith("." + base):
        raise ProvisionError(
            "HOSTNAME_OUT_OF_DOMAIN",
            f"开通服务返回的域名不在 {base} 之内：{host}（拒绝使用，防止被引到别人的域名）",
        )
    if host.count(".") != base.count(".") + 1:
        raise ProvisionError("INVALID_HOSTNAME", f"只接受一级子域：{host}")
    return host


# ── HTTP ───────────────────────────────────────────────────────────────────

class HttpCall(Protocol):
    def __call__(self, method: str, url: str, headers: dict[str, str],
                 body: dict[str, Any] | None) -> tuple[int, Any]: ...


def urllib_call(method: str, url: str, headers: dict[str, str],
                body: dict[str, Any] | None) -> tuple[int, Any]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    # UA 必须显式给：Cloudflare 的浏览器完整性检查默认拦 `Python-urllib/3.x`
    # （403 error code: 1010「banned your browser」）。用 curl 试能过、用插件就
    # 被拦，就是这个原因。
    merged = {"User-Agent": USER_AGENT, **headers}
    req = urllib.request.Request(url, data=data, method=method, headers=merged)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw) if raw else None
        except ValueError:
            return exc.code, {"raw": raw[:300]}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ProvisionError("CLOUDFLARE_UNREACHABLE", f"无法连接开通服务：{exc}") from exc


# ── hosted：投给 Worker ─────────────────────────────────────────────────────

class HostedProvisioner:
    def __init__(self, endpoint: str, enroll_token: str, *,
                 base_domain: str = DEFAULT_BASE_DOMAIN,
                 http: HttpCall = urllib_call) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.enroll_token = enroll_token
        self.base_domain = base_domain
        self.http = http

    def provision(self, port: int, *, subdomain: str | None, host_id: str) -> TunnelRecord:
        status, payload = self.http(
            "POST", f"{self.endpoint}/v1/tunnel",
            {"Authorization": f"Bearer {self.enroll_token}"},
            {"hostId": host_id, "port": int(port), "subdomain": subdomain},
        )
        if status != 200 or not isinstance(payload, dict):
            message = (payload or {}).get("message") if isinstance(payload, dict) else None
            raise ProvisionError("ENROLL_REJECTED",
                                 f"开通服务拒绝了请求（HTTP {status}）：{message or '无返回'}")
        hostname = ensure_within(str(payload.get("hostname") or ""), self.base_domain)
        token = str(payload.get("token") or "")
        tunnel_id = str(payload.get("tunnelId") or "")
        if not token or not tunnel_id:
            raise ProvisionError("ENROLL_BAD_RESPONSE", "开通服务返回缺少 tunnelId 或 token")
        return TunnelRecord(hostname=hostname, tunnel_id=tunnel_id, token=token,
                            provider="hosted", host_id=host_id, port=int(port),
                            base_domain=self.base_domain)


# ── cloudflare：本机直连 4 个 API ──────────────────────────────────────────

class CloudflareProvisioner:
    def __init__(self, account_id: str, api_token: str, *, zone_id: str | None = None,
                 base_domain: str = DEFAULT_BASE_DOMAIN, prefix: str = DEFAULT_PREFIX,
                 http: HttpCall = urllib_call) -> None:
        self.account_id = account_id
        self.api_token = api_token
        self.zone_id = zone_id
        self.base_domain = base_domain
        self.prefix = prefix
        self.http = http

    def _cf(self, method: str, pathname: str, body: dict[str, Any] | None = None) -> Any:
        status, payload = self.http(
            method, f"{CF_API_BASE}{pathname}",
            {"Authorization": f"Bearer {self.api_token}"}, body,
        )
        if status >= 400 or not isinstance(payload, dict) or payload.get("success") is not True:
            errors = (payload or {}).get("errors") if isinstance(payload, dict) else None
            first = (errors or [{}])[0] if isinstance(errors, list) and errors else {}
            raise ProvisionError(
                "CLOUDFLARE_REJECTED",
                f"Cloudflare 拒绝了请求（HTTP {status}）：{first.get('message') or '无详情'}",
            )
        return payload.get("result")

    def _account(self) -> str:
        return self.account_id

    def _ensure_tunnel(self, name: str) -> tuple[str, bool]:
        listed = self._cf("GET", f"/accounts/{self._account()}/cfd_tunnel"
                                 f"?name={urllib.parse.quote(name)}&is_deleted=false")
        hit = next((t for t in (listed or []) if isinstance(t, dict) and t.get("name") == name
                    and (not t.get("deleted_at")
                         or str(t.get("deleted_at")).startswith(_LOCAL_MANAGED_DELETED_AT))), None)
        if hit and hit.get("remote_config") is not False:
            return str(hit["id"]), False
        if hit:
            # 同名 tunnel 是 locally-managed（credentials-file 形态）：远端 ingress 写不进去。
            raise ProvisionError(
                "TUNNEL_LOCAL_MANAGED",
                f"已存在同名本地管理隧道 {name}。请先 `cloudflared tunnel delete {name}` 再重试，"
                "或改用本地管理型开通路径。",
            )
        created = self._cf("POST", f"/accounts/{self._account()}/cfd_tunnel",
                           {"name": name, "config_src": "cloudflare"})
        if not isinstance(created, dict) or not created.get("id"):
            raise ProvisionError("TUNNEL_CREATE_FAILED", "Cloudflare 未返回新建隧道的 id")
        return str(created["id"]), True

    def _ensure_zone(self) -> str:
        if self.zone_id:
            return self.zone_id
        zones = self._cf("GET", f"/zones?name={urllib.parse.quote(self.base_domain)}")
        zone = next((z for z in (zones or []) if isinstance(z, dict)
                     and z.get("name") == self.base_domain), None)
        if not zone:
            raise ProvisionError("ZONE_NOT_FOUND",
                                 f"账号里找不到域名 {self.base_domain}（检查 ZONE_ID 或域名是否已接入）")
        return str(zone["id"])

    def provision(self, port: int, *, subdomain: str | None, host_id: str) -> TunnelRecord:
        label = (subdomain or subdomain_for(host_id, self.prefix)).lower()
        if not label.startswith(f"{self.prefix}-") or not _LABEL_RE.match(label):
            raise ProvisionError("INVALID_SUBDOMAIN", f"子域不合法：{label}")
        hostname = ensure_within(f"{label}.{self.base_domain}", self.base_domain)

        tunnel_id, _created = self._ensure_tunnel(label)
        zone_id = self._ensure_zone()

        token = self._cf("GET", f"/accounts/{self._account()}/cfd_tunnel/{tunnel_id}/token")
        if not isinstance(token, str) or not token:
            raise ProvisionError("TOKEN_EMPTY", "Cloudflare 返回的隧道 token 为空")

        # ingress 每次重写：端口顺延必须跟着走；末条兜底是 CF 的硬要求。
        # httpHostHeader 固定为对外域名：WebSocket 升级时 Origin/Host 必须与
        # 绑定域名一致，否则 Cloudflare 会按 host_mismatch 拒绝；同时桥侧 Host
        # 白名单才能真正按隧道域名校验，而不是看到 127.0.0.1。
        self._cf("PUT", f"/accounts/{self._account()}/cfd_tunnel/{tunnel_id}/configurations",
                 {"config": {"ingress": [
                     {"hostname": hostname, "service": f"http://127.0.0.1:{int(port)}",
                      "originRequest": {"httpHostHeader": hostname}},
                     {"service": "http_status:404"},
                 ]}})

        target = f"{tunnel_id}.cfargotunnel.com"
        records = self._cf("GET", f"/zones/{zone_id}/dns_records?type=CNAME"
                                  f"&name={urllib.parse.quote(hostname)}")
        existing = next((r for r in (records or []) if isinstance(r, dict)), None)
        record = {"type": "CNAME", "name": hostname, "content": target,
                  "proxied": True, "ttl": 1}
        if existing and str(existing.get("content") or "").lower() == target:
            pass  # 已指向正确：幂等跳过
        elif existing:
            self._cf("PUT", f"/zones/{zone_id}/dns_records/{existing['id']}", record)
        else:
            self._cf("POST", f"/zones/{zone_id}/dns_records",
                     {**record, "comment": "hermes mobile companion tunnel"})

        return TunnelRecord(hostname=hostname, tunnel_id=tunnel_id, token=token,
                            provider="cloudflare", host_id=host_id, port=int(port),
                            base_domain=self.base_domain)


# ── 凭据与装配 ──────────────────────────────────────────────────────────────

_SECRET_KEYS = (
    "HERMES_CF_API_TOKEN", "HERMES_CF_ACCOUNT_ID", "HERMES_CF_ZONE_ID",
    "HERMES_ENROLL_TOKEN", "HERMES_TUNNEL_ENROLL_URL",
    "HERMES_TUNNEL_BASE_DOMAIN", "HERMES_TUNNEL_PREFIX",
)


def load_secrets(state_dir: Path) -> dict[str, str]:
    """环境变量优先，其次 `state_dir/cloudflare.env`（0600，KEY=VALUE）。"""
    values: dict[str, str] = {}
    path = state_dir / "cloudflare.env"
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            values[key.strip()] = val.strip().strip('"').strip("'")
    except OSError:
        pass
    for key in _SECRET_KEYS:
        env = os.environ.get(key)
        if env:
            values[key] = env
    return values


def provisioner_from(secrets_map: dict[str, str],
                     http: HttpCall = urllib_call) -> HostedProvisioner | CloudflareProvisioner:
    base = secrets_map.get("HERMES_TUNNEL_BASE_DOMAIN") or DEFAULT_BASE_DOMAIN
    prefix = secrets_map.get("HERMES_TUNNEL_PREFIX") or DEFAULT_PREFIX
    enroll_token = secrets_map.get("HERMES_ENROLL_TOKEN", "")
    if enroll_token:
        endpoint = secrets_map.get("HERMES_TUNNEL_ENROLL_URL") or DEFAULT_ENROLL_URL
        return HostedProvisioner(endpoint, enroll_token, base_domain=base, http=http)
    api_token = secrets_map.get("HERMES_CF_API_TOKEN", "")
    account_id = secrets_map.get("HERMES_CF_ACCOUNT_ID", "")
    if api_token and account_id:
        return CloudflareProvisioner(account_id, api_token,
                                     zone_id=secrets_map.get("HERMES_CF_ZONE_ID") or None,
                                     base_domain=base, prefix=prefix, http=http)
    raise ProvisionError(
        "TUNNEL_NOT_CONFIGURED",
        "尚未配置固定地址开通凭据：请在 $HERMES_HOME/companion/cloudflare.env 写入 "
        "HERMES_ENROLL_TOKEN（产品形态）或 HERMES_CF_API_TOKEN + HERMES_CF_ACCOUNT_ID（自托管）。",
    )
