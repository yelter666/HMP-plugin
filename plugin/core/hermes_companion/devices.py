"""设备注册表。

安全取舍：
- 落盘只存 token 的 **sha256(salt + token)**，不存明文；泄漏文件不等于泄漏设备。
- 文件权限 0600，目录 0700。
- 原子写（tmp + os.replace），崩溃不会留下半个 JSON。
- 超过上限时挤掉「最久未活跃」的一台，并让它的下一次请求拿到 401 REVOKED。
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .constants import (
    DEVICE_LIMIT,
    DEVICE_NAME_MAX,
    DEVICE_TOKEN_BYTES,
    DEVICE_TOKEN_PREFIX,
)


@dataclass
class Device:
    device_id: str
    name: str
    salt: str
    token_hash: str
    created_at: float
    last_seen_at: float
    platform: str = ""
    app_version: str = ""
    # App 端稳定标识（UUID）。同一 client_id 重新扫码 = 更新记录，不新增行。
    # 旧版落盘文件没有这个字段，默认空串兼容读取。
    client_id: str = ""

    def to_public(self) -> dict:
        """给 UI 的视图：绝不带 salt / token_hash。"""
        return {
            "device_id": self.device_id,
            "name": self.name,
            "platform": self.platform,
            "app_version": self.app_version,
            "created_at": self.created_at,
            "last_seen_at": self.last_seen_at,
        }


@dataclass
class _State:
    devices: list[Device] = field(default_factory=list)


def _hash(salt: str, token: str) -> str:
    return hashlib.sha256((salt + token).encode()).hexdigest()


def new_token() -> str:
    return DEVICE_TOKEN_PREFIX + secrets.token_urlsafe(DEVICE_TOKEN_BYTES)


class DeviceRegistry:
    def __init__(self, path: Path, limit: int = DEVICE_LIMIT) -> None:
        self.path = Path(path)
        self.limit = limit
        self._devices: list[Device] = []
        # 桥是多线程的（ThreadingHTTPServer）：`register` 的「查 client_id → 追加」
        # 与 `revoke`/`revoke_all` 的「重建列表」并发时，同一台手机能被登记两次、
        # 或刚登记的设备被一次并发清空带走。`verify`/`list` 与写入并发还会触发
        # 「list changed size during iteration」。这里统一用可重入锁串起来。
        self._lock = threading.RLock()
        self.load()

    # ---- 持久化 ----
    def load(self) -> None:
        with self._lock:
            self._load_locked()

    def _load_locked(self) -> None:
        if not self.path.exists():
            self._devices = []
            return
        try:
            raw = json.loads(self.path.read_text() or "{}")
        except (json.JSONDecodeError, OSError):
            # 坏文件不静默清空：备份后从空表开始，避免用户设备凭空消失又查不到原因
            backup = self.path.with_suffix(f".corrupt.{int(time.time())}")
            try:
                self.path.replace(backup)
            except OSError:
                pass
            self._devices = []
            return
        self._devices = [Device(**row) for row in raw.get("devices", []) if isinstance(row, dict)]

    def save(self) -> None:
        with self._lock:
            self._save_locked()

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        payload = json.dumps({"version": 1, "devices": [asdict(d) for d in self._devices]},
                             ensure_ascii=False, indent=2)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".devices-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    # ---- 查询 ----
    def list(self) -> list[Device]:
        with self._lock:
            return sorted(self._devices, key=lambda d: d.last_seen_at, reverse=True)

    def count(self) -> int:
        with self._lock:
            return len(self._devices)

    def revoke(self, device_id: str) -> bool:
        with self._lock:
            before = len(self._devices)
            self._devices = [d for d in self._devices if d.device_id != device_id]
            if len(self._devices) != before:
                self._save_locked()
                return True
            return False

    def revoke_all(self) -> int:
        with self._lock:
            n = len(self._devices)
            self._devices = []
            self._save_locked()
            return n

    # ---- 注册与鉴权 ----
    def register(self, *, name: str, platform: str = "", app_version: str = "",
                 client_id: str = "") -> tuple[Device, str, list[str]]:
        """登记一台设备，返回 (device, 明文 token, 被挤占的 device_id 列表)。

        明文 token 只在这一刻存在，之后永久不可取回。

        同一台手机重新扫码不是新增一行：`client_id`（App 端生成的稳定 UUID）
        命中已有记录时，就地更新设备名/平台/版本与令牌，复用原 device_id——
        否则每次重扫码都会在面板上多出一台「设备」，列表很快被同一条 iPhone
        刷满。不带 client_id 的旧客户端走原路径（新建），行为向后兼容。
        """
        evicted: list[str] = []
        with self._lock:
            return self._register_locked(name=name, platform=platform,
                                         app_version=app_version, client_id=client_id,
                                         evicted=evicted)

    def _register_locked(self, *, name: str, platform: str, app_version: str,
                         client_id: str, evicted: list[str]) -> tuple[Device, str, list[str]]:
        existing: Device | None = None
        if client_id:
            existing = next((d for d in self._devices if d.client_id == client_id), None)

        token = new_token()
        salt = secrets.token_hex(16)
        now = time.time()

        if existing is not None:
            # 更新而非新增：created_at 保留首配时间，token 换新（旧的立即失效）。
            existing.name = (name or existing.name or "未命名设备").strip()[:DEVICE_NAME_MAX]
            existing.platform = (platform or existing.platform)[:32]
            existing.app_version = (app_version or existing.app_version)[:32]
            existing.last_seen_at = now
            existing.salt = salt
            existing.token_hash = _hash(salt, token)
            self.save()
            return existing, token, evicted

        while len(self._devices) >= self.limit:
            victim = min(self._devices, key=lambda d: d.last_seen_at)
            evicted.append(victim.device_id)
            self._devices.remove(victim)

        device = Device(
            device_id="dev_" + secrets.token_hex(8),
            name=(name or "未命名设备").strip()[:DEVICE_NAME_MAX],
            salt=salt,
            token_hash=_hash(salt, token),
            created_at=now,
            last_seen_at=now,
            platform=platform[:32],
            app_version=app_version[:32],
        )
        device.client_id = client_id[:64]
        self._devices.append(device)
        self.save()
        return device, token, evicted

    def verify(self, token: str) -> Device | None:
        """常量时间比对全部设备（设备数很小，无需索引）。

        遍历期间必须持锁：`register`/`revoke` 会重建列表，并发时 `for ... in
        self._devices` 会抛 `dictionary changed size` 级别的 RuntimeError，
        表现是「偶尔一次请求 500」。
        """
        if not token:
            return None
        with self._lock:
            for device in self._devices:
                # salt 在重配时会被换掉，比对必须和读取在同一把锁里，
                # 否则会拿旧 salt 去撞新 hash（合法令牌被误判失效）。
                if secrets.compare_digest(_hash(device.salt, token), device.token_hash):
                    return device
        return None

    def touch(self, device_id: str) -> None:
        """更新活跃时间。不每次落盘——高频 touch 会把磁盘写穿，交给 flush 定时。"""
        with self._lock:
            for device in self._devices:
                if device.device_id == device_id:
                    device.last_seen_at = time.time()
                    return

    def flush(self) -> None:
        self.save()
