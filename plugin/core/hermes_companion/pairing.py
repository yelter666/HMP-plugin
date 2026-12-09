"""配对码与二维码载荷。

二维码是「零手输」的唯一来源：它必须自带完整连接网址。载荷只含连接信息，
**绝不含设备令牌、票据、install 密钥**——扫码者仍需用配对码兑换一次。

载荷格式（与 PRD §5.2 一致）：
    hermes://pair?v=1&addr=<主地址>&lan=<局域网地址>&c=<配对码>&h=<install_id>&m=<lan|tunnel>&n=<主机名>
"""
from __future__ import annotations

import hashlib
import secrets
import threading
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
            raise PairingError("PAIRING_EXPIRED",
                               f"配对码已过期（{PAIRING_TTL_SECONDS // 60} 分钟有效），请重新出码",
                               retryable=True)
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
    """进程内出码池：局域网与远程各留一张，互不覆盖。

    为什么不能共用一张：面板现在同时展示两张二维码，用户可能先扫远程再扫局域网。
    单码池里第二张会把第一张静默作废，手机拿到旧二维码只会得到 PAIRING_NONE。
    每条通道仍保持「同一时刻只有一个活跃码」的语义——多码会让「哪个才对」变成猜测。
    """

    def __init__(self) -> None:
        self._offers: dict[str, PairingOffer] = {}
        self._suppressed: dict[str, bool] = {}
        self._default_mode = _MODE_LAN
        # 已核销/过期/被替换的码只留摘要：手机扫到旧二维码时要给出精确原因，
        # 而不是含糊的「没有可用码」。不保存明文配对码，且只留一小段时间。
        self._retired: dict[str, tuple[float, str]] = {}
        # 桥是 ThreadingHTTPServer：每个请求一个线程。`consume` 是「检查 → 写入」
        # 两段，没锁时两个线程能同时通过 `redeemed` 检查、各领一个设备令牌
        # （实测 16 线程 × 60 轮里有约 1/8 的轮次双发）；`issue` 与 `consume`
        # 并发还会让 `_offers.values()` 在迭代中变长而抛 RuntimeError。
        self._lock = threading.RLock()

    @staticmethod
    def _digest(code: str) -> str:
        return hashlib.sha256(code.strip().encode("utf-8")).hexdigest()

    def _retire(self, offer: PairingOffer, reason: str) -> None:
        now = time.time()
        self._retired[self._digest(offer.code)] = (now, reason)
        cutoff = now - PAIRING_TTL_SECONDS * 2
        self._retired = {k: v for k, v in self._retired.items() if v[0] >= cutoff}

    def current_for(self, mode: str) -> PairingOffer | None:
        """某条通道当前可展示的码；锁死/过期/核销都不算。"""
        with self._lock:
            offer = self._offers.get(mode)
            return offer if offer and offer.usable else None

    @property
    def current(self) -> PairingOffer | None:
        """旧调用方视角：当前主通道的码。新代码请用 current_for(mode)。"""
        return self.current_for(self._default_mode)

    def issue(self, *, mode: str, addr: str, install_id: str,
              lan: str | None = None, host_name: str = "") -> PairingOffer:
        if mode not in _MODES:
            raise ValueError(f"mode 必须是 {_MODES} 之一，收到 {mode!r}")
        with self._lock:
            old = self._offers.get(mode)
            if old and old.usable:
                # 同一通道重新出码：旧二维码不能继续用，但要给「已更新」的精确提示。
                self._retire(old, "PAIRING_SUPERSEDED")
            self._offers[mode] = PairingOffer(
                code=new_code(), mode=mode, addr=addr, lan=lan,
                install_id=install_id, host_name=host_name,
            )
            self._suppressed[mode] = False
            self._default_mode = mode
            return self._offers[mode]

    def consume(self, code: str, *, install_id: str | None = None) -> PairingOffer:
        # 整段在锁内：`redeem` 是「检查 redeemed → 置位」两段，中间被切走就会
        # 让同一个码发出两个令牌（实测并发下确有此现象）。
        with self._lock:
            return self._consume_locked(code, install_id=install_id)

    def _consume_locked(self, code: str, *, install_id: str | None = None) -> PairingOffer:
        # 两张码并存：按码反查属于哪条通道，而不是只读「当前主通道」。
        # 锁死的码也留在 _offers 里，仍要走 redeem() 才能给出 PAIRING_LOCKED。
        digest = self._digest(code)
        offer = next((item for item in self._offers.values()
                      if self._digest(item.code) == digest), None)
        retired = self._retired.get(digest)
        # 已核销/已过期/已锁死的码：优先用退休摘要给出精确原因，别再走 redeem。
        if offer is not None and not offer.usable and retired:
            raise self._retired_error(retired[1])
        if offer is None:
            if retired:
                raise self._retired_error(retired[1])
            # 错码要计入当前所有活跃码的失败次数（客户端不一定声明通道）。
            # 否则两张码并存时，猜错一次不会触发限次，暴力破解成本直接归零。
            active = [item for item in self._offers.values() if item.usable]
            if not active:
                raise self._no_usable_offer_error()
            errors: list[PairingError] = []
            for item in active:
                try:
                    item.redeem(code, install_id=install_id)
                except PairingError as exc:
                    errors.append(exc)
                    if exc.code in ("PAIRING_ALREADY_USED", "PAIRING_EXPIRED", "PAIRING_LOCKED"):
                        self._retire(item, exc.code)
            # 最后一次错码可能刚好把试错次数用完：此时要报「锁死」而不是
            # 刚才那句「还可尝试 0 次」——后者会让人继续试同一张码。
            locked = next((item for item in self._offers.values()
                           if item.attempts >= PAIRING_MAX_ATTEMPTS), None)
            if locked is not None and errors and errors[-1].code == "PAIRING_CODE_MISMATCH":
                raise self._retired_error("PAIRING_LOCKED")
            raise errors[0]
        try:
            offer.redeem(code, install_id=install_id)
        except PairingError as exc:
            if exc.code in ("PAIRING_ALREADY_USED", "PAIRING_EXPIRED", "PAIRING_LOCKED"):
                self._retire(offer, exc.code)
            raise
        self._retire(offer, "PAIRING_ALREADY_USED")
        return offer

    def _no_usable_offer_error(self) -> PairingError:
        """一张码都没有时，说清最接近的那个原因。

        `PAIRING_NONE`（「没有可用码」）只在真的没出过码时才对。锁死或过期
        都会落在「有 offer 但不可用」上，直接回 NONE 会让用户以为是面板没出码，
        而正确动作是换一张新码 —— 尝试次数已被耗尽这件事必须说出来。
        """
        offers = list(self._offers.values())
        if not offers:
            return PairingError(
                "PAIRING_NONE",
                "当前没有可用的配对码，请在电脑插件面板点「重新生成」后再扫",
                retryable=True,
            )
        if any(item.attempts >= PAIRING_MAX_ATTEMPTS for item in offers):
            return self._retired_error("PAIRING_LOCKED")
        if all(item.expired() for item in offers):
            return self._retired_error("PAIRING_EXPIRED")
        if all(item.redeemed for item in offers):
            return self._retired_error("PAIRING_ALREADY_USED")
        return PairingError(
            "PAIRING_NONE",
            "当前没有可用的配对码，请在电脑插件面板点「重新生成」后再扫",
            retryable=True,
        )

    @staticmethod
    def _retired_error(reason: str) -> PairingError:
        hint = "请在电脑插件面板点「重新生成」，再扫新二维码"
        if reason == "PAIRING_ALREADY_USED":
            # 桥接口历史契约：重复消费仍报 PAIRING_NONE，只把文案说清楚。
            return PairingError("PAIRING_NONE", f"这个配对码已经用过一次，{hint}", retryable=True)
        if reason == "PAIRING_SUPERSEDED":
            return PairingError("PAIRING_NONE",
                                "这个配对码已被新版替换，请扫面板上的新二维码", retryable=True)
        if reason == "PAIRING_EXPIRED":
            return PairingError("PAIRING_EXPIRED", f"配对码已过期（3 分钟有效），{hint}", retryable=True)
        return PairingError("PAIRING_LOCKED", f"配对码尝试次数过多，{hint}", retryable=True)

    def clear(self, mode: str | None = None) -> None:
        """不传 mode = 全清（停止连接）；传 mode = 只清那一条通道。"""
        with self._lock:
            if mode is None:
                self._offers.clear()
                self._suppressed = {name: True for name in _MODES}
                return
            self._offers.pop(mode, None)
            self._suppressed[mode] = True
