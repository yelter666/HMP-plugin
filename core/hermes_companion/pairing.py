"""配对码与二维码载荷。

二维码是「零手输」的唯一来源：它必须自带完整连接网址。载荷只含连接信息，
**绝不含设备令牌、票据、install 密钥**——扫码者仍需用配对码兑换一次。

载荷格式（与 PRD §5.2 一致）：
    hermes://pair?v=1&addr=<主地址>&lan=<局域网地址>&c=<配对码>&h=<install_id>&m=<lan|tunnel>&n=<主机名>
"""
from __future__ import annotations

import hashlib
import secrets
import time
from dataclasses import dataclass, field
from urllib.parse import parse_qs, quote, urlparse

from .constants import PAIRING_CODE_DIGITS, PAIRING_MAX_ATTEMPTS, PAIRING_TTL_SECONDS

SCHEME = "hermes"
HOST = "pair"
_MODE_LAN = "lan"
_MODE_TUNNEL = "tunnel"
_MODES = (_MODE_LAN, _MODE_TUNNEL)


class PairingError(Exception):
    """配对失败。code 是桥自有错误码，直接给移动端做分支。"""

    def __init__(self, code: str, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


def new_code(digits: int = PAIRING_CODE_DIGITS) -> str:
    """数字码：便于口头转述；secrets 而非 random。"""
    return "".join(str(secrets.randbelow(10)) for _ in range(digits))


def build_payload(
    *,
    addr: str,
    code: str,
    install_id: str,
    mode: str = _MODE_LAN,
    lan: str | None = None,
    host_name: str = "",
    version: int = 1,
) -> str:
    """构造二维码文本。addr 为手机应连的主地址（局域网 IP 或隧道域名）。"""
    if mode not in _MODES:
        raise ValueError(f"mode 必须是 {_MODES} 之一，收到 {mode!r}")
    if not addr.startswith(("http://", "https://", "ws://", "wss://")):
        raise ValueError(f"addr 必须是带 scheme 的网址，收到 {addr!r}")

    parts = [f"v={version}", f"addr={quote(addr, safe='')}", f"c={sanitize_code(code)}",
             f"h={quote(install_id, safe='')}", f"m={mode}"]
    if lan and lan != addr:
        parts.append(f"lan={quote(lan, safe='')}")
    if host_name:
        parts.append(f"n={quote(host_name, safe='')}")
    return f"{SCHEME}://{HOST}?" + "&".join(parts)


def sanitize_code(value: str) -> str:
    """配对码只允许数字，做一次兜底校验，避免把任意串塞进 URL。"""
    return "".join(ch for ch in value if ch.isdigit())[:PAIRING_CODE_DIGITS]


@dataclass(frozen=True)
class PairPayload:
    version: int
    addr: str
    code: str
    install_id: str
    mode: str
    lan: str | None = None
    host_name: str = ""
    raw: str = ""

    @property
    def is_https(self) -> bool:
        return self.addr.startswith("https://") or self.addr.startswith("wss://")

    def candidates(self) -> list[str]:
        """选路顺序：主地址优先，局域网地址兜底（同一主机两个入口）。"""
        out = [self.addr]
        if self.lan and self.lan not in out:
            out.append(self.lan)
        return out


def parse_payload(text: str) -> PairPayload:
    """解析二维码文本。对缺字段/坏 scheme 明确报错，不做猜测。"""
    text = (text or "").strip()
    parsed = urlparse(text)
    if parsed.scheme != SCHEME:
        raise PairingError("PAYLOAD_INVALID", f"不是 {SCHEME}:// 配对链接")
    if parsed.netloc != HOST:
        raise PairingError("PAYLOAD_INVALID", f"未知配对类型 {parsed.netloc!r}")

    qs = parse_qs(parsed.query)
    get = lambda key: (qs.get(key) or [""])[0]  # noqa: E731

    try:
        version = int(get("v") or "0")
    except ValueError:
        version = 0
    if version != 1:
        raise PairingError("PAYLOAD_VERSION", f"不支持的载荷版本 v={version}，请升级 App")

    addr, code, install_id = get("addr"), get("c"), get("h")
    missing = [name for name, value in (("addr", addr), ("c", code), ("h", install_id)) if not value]
    if missing:
        raise PairingError("PAYLOAD_INVALID", f"载荷缺少字段：{','.join(missing)}")

    mode = get("m") or _MODE_LAN
    if mode not in _MODES:
        # 声明与事实不符时以事实为准：app 端据此仍可尝试连接
        mode = _MODE_LAN

    return PairPayload(
        version=version,
        addr=addr,
        code=code,
        install_id=install_id,
        mode=mode,
        lan=get("lan") or None,
        host_name=get("n") or "",
        raw=text,
    )


@dataclass
class PairingOffer:
    """一次出码的全部状态。过期或次数用尽即失效，不做静默续期。"""

    code: str
    mode: str
    addr: str
    lan: str | None
    install_id: str
    host_name: str = ""
    created_at: float = field(default_factory=time.time)
    attempts: int = 0
    redeemed: bool = False

    @property
    def expires_at(self) -> float:
        return self.created_at + PAIRING_TTL_SECONDS

    def expired(self, now: float | None = None) -> bool:
        return (now or time.time()) >= self.expires_at

    @property
    def usable(self) -> bool:
        """还能签发给新手机吗：核销、过期、锁定三种状态都不算。"""
        return (not self.redeemed and not self.expired()
                and self.attempts < PAIRING_MAX_ATTEMPTS)

    @property
    def remaining(self) -> int:
        return max(0, int(self.expires_at - time.time()))

    def payload(self) -> str:
        return build_payload(
            addr=self.addr, code=self.code, install_id=self.install_id,
            mode=self.mode, lan=self.lan, host_name=self.host_name,
        )

    def redeem(self, code: str, *, install_id: str | None = None, now: float | None = None) -> None:
        """校验并从池中核销。失败抛 PairingError，成功不返回令牌（由注册表发）。"""
        if self.redeemed:
            raise PairingError("PAIRING_ALREADY_USED", "配对码已被使用，请重新出码")
        if self.expired(now):
            raise PairingError("PAIRING_EXPIRED", "配对码已过期，请重新出码", retryable=True)
        if self.attempts >= PAIRING_MAX_ATTEMPTS:
            raise PairingError("PAIRING_LOCKED", "尝试次数过多，请重新出码")
        if install_id and install_id != self.install_id:
            # 二维码指向另一台主机：拒绝并明确告知，不静默降级
            raise PairingError("HOST_MISMATCH", "该配对码属于另一台主机")

        # 定长比较，避免时序侧信道
        if not secrets.compare_digest(code.strip(), self.code):
            self.attempts += 1
            left = PAIRING_MAX_ATTEMPTS - self.attempts
            raise PairingError("PAIRING_CODE_MISMATCH", f"配对码不正确，还可尝试 {max(0, left)} 次",
                               retryable=left > 0)

        self.redeemed = True


class PairingPool:
    """进程内出码池。同一时刻只应有一个活跃码——多码会让「哪个才对」变成猜测。"""

    def __init__(self) -> None:
        self._offer: PairingOffer | None = None
        self._suppressed = False  # 显式 cancel_pairing() 后不再自动补码
        # 已核销/过期的码只留摘要：手机扫到旧二维码时要给出精确原因，
        # 而不是含糊的「没有可用码」。不保存明文配对码，且只留一小段时间。
        self._retired: dict[str, tuple[float, str]] = {}

    @staticmethod
    def _digest(code: str) -> str:
        return hashlib.sha256(code.strip().encode("utf-8")).hexdigest()

    def _retire(self, offer: PairingOffer, reason: str) -> None:
        now = time.time()
        self._retired[self._digest(offer.code)] = (now, reason)
        cutoff = now - PAIRING_TTL_SECONDS * 2
        self._retired = {k: v for k, v in self._retired.items() if v[0] >= cutoff}

    @property
    def current(self) -> PairingOffer | None:
        # 锁死的码虽然还留在池里（为了给出 PAIRING_LOCKED 的精确错误），
        # 但不再是「可展示/可复用」的活跃码：status() 不再展示它。
        if self._offer and not self._offer.usable:
            return None
        return self._offer

    @property
    def needs_refresh(self) -> bool:
        """面板可自动补码的情形：已核销/已过期/临期。
        显式取消与尝试次数锁定都必须保持「无可用码」，不能被自动补码覆盖。"""
        offer = self._offer
        if self._suppressed or offer is None:
            return False
        if offer.attempts >= PAIRING_MAX_ATTEMPTS:
            return False
        return offer.redeemed or offer.expired() or offer.remaining <= 30

    def issue(self, *, mode: str, addr: str, install_id: str,
              lan: str | None = None, host_name: str = "") -> PairingOffer:
        self._suppressed = False
        self._offer = PairingOffer(
            code=new_code(), mode=mode, addr=addr, lan=lan,
            install_id=install_id, host_name=host_name,
        )
        return self._offer

    def consume(self, code: str, *, install_id: str | None = None) -> PairingOffer:
        # 直接读 _offer 而不是 current：锁死的码仍要走 redeem() 才能给出
        # PAIRING_LOCKED，而不是含糊的 PAIRING_NONE。
        offer = self._offer
        digest = self._digest(code)
        retired = self._retired.get(digest)
        if offer is None or offer.redeemed or offer.expired():
            if retired:
                raise self._retired_error(retired[1])
            raise PairingError(
                "PAIRING_NONE",
                "当前没有可用的配对码，请在电脑插件面板点「重新生成」后再扫",
                retryable=True,
            )
        try:
            offer.redeem(code, install_id=install_id)
        except PairingError as exc:
            if exc.code in ("PAIRING_ALREADY_USED", "PAIRING_EXPIRED", "PAIRING_LOCKED"):
                self._retire(offer, exc.code)
            raise
        self._retire(offer, "PAIRING_ALREADY_USED")
        return offer

    @staticmethod
    def _retired_error(reason: str) -> PairingError:
        hint = "请在电脑插件面板点「重新生成」，再扫新二维码"
        if reason == "PAIRING_ALREADY_USED":
            # 桥接口历史契约：重复消费仍报 PAIRING_NONE，只把文案说清楚。
            return PairingError("PAIRING_NONE", f"这个配对码已经用过一次，{hint}", retryable=True)
        if reason == "PAIRING_EXPIRED":
            return PairingError("PAIRING_EXPIRED", f"配对码已过期（5 分钟有效），{hint}", retryable=True)
        return PairingError("PAIRING_LOCKED", f"配对码尝试次数过多，{hint}", retryable=True)

    def clear(self) -> None:
        self._offer = None
        self._suppressed = True
