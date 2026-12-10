"""在线会话表：桥要知道「哪台手机正连着」，撤销才能立刻生效。

PRD 的验收有一条是「撤销立即失效」。只在下次 HTTP 请求时校验是不够的——
手机上正开着会话流，用户点了「移除设备」，画面不能继续往下刷。
所以桥必须持有一张连接表，撤销时主动下发 close。
"""
from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque

from .wsproto import WSConnection

# 已结束连接的留存条数。手机频繁断连时最需要的就是「上一次为什么断」，
# 但这是诊断信息、不是审计日志：有界、只在内存、进程退出即散。
RECENT_LIMIT = 50


@dataclass
class LiveSession:
    device_id: str
    device_name: str
    peer: str
    conn: WSConnection
    connected_at: float = field(default_factory=time.time)
    frames_in: int = 0
    frames_out: int = 0
    # 收尸原因。三个字段都由 close() 写入——桥里所有关闭路径都必须走它，
    # 否则诊断信息会缺最关键的一行（谁断的、什么码、多久）。
    close_code: int = 0
    close_reason: str = ""
    closed_at: float = 0.0
    _closed: bool = False

    def close(self, code: int, reason: str = "") -> None:
        if self._closed:
            return
        self._closed = True
        self.close_code = int(code)
        self.close_reason = (reason or "")[:120]
        self.closed_at = time.time()
        try:
            self.conn.close(code, reason)
        except Exception:  # noqa: BLE001 - 关闭路径不允许抛
            pass
        self.conn.shutdown()

    @property
    def closed(self) -> bool:
        return self._closed

    def to_public(self) -> dict[str, Any]:
        public: dict[str, Any] = {
            "device_id": self.device_id,
            "device_name": self.device_name,
            "peer": self.peer,
            "connected_at": self.connected_at,
            "frames_in": self.frames_in,
            "frames_out": self.frames_out,
        }
        if self._closed:
            public.update({
                "closed_at": self.closed_at,
                "close_code": self.close_code,
                "close_reason": self.close_reason,
                "duration_s": round(max(0.0, self.closed_at - self.connected_at), 1),
            })
        return public


class SessionHub:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: list[LiveSession] = []
        # 最近结束的连接（新的在前）。断线排查几乎全靠这张表：
        # 「断了几次、每次什么码、活了多少秒」比任何计数器都有说服力。
        self._recent: Deque[dict[str, Any]] = deque(maxlen=RECENT_LIMIT)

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
            # 无论关闭路径有没有走 session.close（异常退出、线程被杀），
            # 这一条都要落到 recent 里——丢掉它就等于丢掉一次断线的证据。
            if session.closed:
                self._recent.appendleft(session.to_public())
            else:
                # 未显式关闭就消失的连接，按「异常收尸」记账，别让它凭空不见。
                session.close_code = session.close_code or 1006
                session.close_reason = session.close_reason or "连接未经关闭帧消失"
                session.closed_at = session.closed_at or time.time()
                session._closed = True
                self._recent.appendleft(session.to_public())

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

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        """最近结束的连接，新的在前。默认 20 条够诊断，全量在 `snapshot`。"""
        with self._lock:
            return list(self._recent)[:max(0, limit)]

    def close_stats(self) -> dict[str, int]:
        """按关闭码分类的计数。给「一分钟断 8 次」这类判断一个一眼可见的依据。"""
        with self._lock:
            counts: dict[str, int] = {}
            for item in self._recent:
                key = str(item.get("close_code") or 0)
                counts[key] = counts.get(key, 0) + 1
            return counts

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return [s.to_public() for s in self._sessions]
