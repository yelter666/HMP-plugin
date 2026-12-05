"""在线会话表：桥要知道「哪台手机正连着」，撤销才能立刻生效。

PRD 的验收有一条是「撤销立即失效」。只在下次 HTTP 请求时校验是不够的——
手机上正开着会话流，用户点了「移除设备」，画面不能继续往下刷。
所以桥必须持有一张连接表，撤销时主动下发 close。
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .wsproto import WSConnection


@dataclass
class LiveSession:
    device_id: str
    device_name: str
    peer: str
    conn: WSConnection
    connected_at: float = field(default_factory=time.time)
    frames_in: int = 0
    frames_out: int = 0
    _closed: bool = False

    def close(self, code: int, reason: str = "") -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.conn.close(code, reason)
        except Exception:  # noqa: BLE001 - 关闭路径不允许抛
            pass
        self.conn.shutdown()

    def to_public(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "device_name": self.device_name,
            "peer": self.peer,
            "connected_at": self.connected_at,
            "frames_in": self.frames_in,
            "frames_out": self.frames_out,
        }


class SessionHub:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: list[LiveSession] = []

    def register(self, device_id: str, conn: WSConnection, *, device_name: str = "",
                 peer: str = "") -> LiveSession:
        session = LiveSession(device_id=device_id, device_name=device_name, peer=peer, conn=conn)
        with self._lock:
            self._sessions.append(session)
        return session

    def unregister(self, session: LiveSession) -> None:
        with self._lock:
            if session in self._sessions:
                self._sessions.remove(session)

    def close_device(self, device_id: str, code: int, reason: str = "") -> int:
        with self._lock:
            targets = [s for s in self._sessions if s.device_id == device_id]
        for session in targets:
            session.close(code, reason)
        return len(targets)

    def close_all(self, code: int, reason: str = "") -> int:
        with self._lock:
            targets = list(self._sessions)
        for session in targets:
            session.close(code, reason)
        return len(targets)

    def count(self) -> int:
        with self._lock:
            return len(self._sessions)

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return [s.to_public() for s in self._sessions]
