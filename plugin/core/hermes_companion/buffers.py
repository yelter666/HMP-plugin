"""断线补帧：桥替手机留住「刚说过、还没说完」的那一小段。

为什么桥要自己留（之前的空白）：
手机重连后靠上游 `session.events.since` + `replay_epoch` 续接，这套机制只在
**上游还认这个游标**时有效。上游重启（1012）、会话被重建、事件滚出 replay
窗口之后，手机只剩「整份历史重拉」一条路；更糟的是发送途中断线——手机那头
`prompt.submit` 的 await 直接失败，界面报「发送失败」，用户只能手动重发，
而主机其实已经收下并在跑。

所以桥留一小段：每台设备最近若干帧（帧数、字节、TTL 全有上限），外加
「哪几次提交还没被确认开始」。帧**原样**存、不做任何改写；手机用自己本来就
维护的 `seq` / `replay_epoch` 当游标来取，语义与上游 `events.since` 同构，
所以两边可以接着用同一个水位，不需要新概念。

三条硬约束：
1. 分设备：缓冲表按 device_id 分区，取帧只取本分区，别的设备拿不到；
2. 有界：帧数、字节、设备数、时间都有上限，超出从最旧的丢；
3. 不存 prompt 正文：`PendingSubmit` 只记 session_id / submission_id / 时间，
   足以回答「这次提交到底到没到主机」，又不把用户内容多留一份。
"""
from __future__ import annotations

import json
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque

# 每台设备留多少帧。一轮回答的增量通常在几十帧量级；240 足够覆盖一次
# 断线 + 重连窗口，再多就是在替上游做 replay 了（那不该是桥的职责）。
FRAME_LIMIT = 240
# 每台设备留多少字节。图片/工具输出会突然变大，按字节封顶才不会被一帧撑爆。
BYTE_LIMIT = 512 * 1024
# 帧的有效期。超过就没必要留了：手机重连后上游 `events.since` 一般能补上。
BUFFER_TTL_SECONDS = 300.0
# 最多替几台设备留着（设备上限是 2，留 4 是给「刚被挤掉的旧设备」一点余量）。
DEVICE_LIMIT = 4
# 一次 replay 最多回多少帧。超出让客户端接着用上游续接，别把一帧做大。
REPLAY_MAX = 200
# 在途提交留几条、留多久。只用来判「到没到主机」，不承担投递语义。
PENDING_MAX = 4
PENDING_TTL_SECONDS = 180.0


# 一轮跑完的事件类型（与 iOS `apply(type:)` 的分支对齐）。见到任意一个，
# 在途提交就算结清——宽限期不必再空等满。
RUN_END_TYPES = frozenset({"message.complete", "run.complete", "run.failed", "error"})


@dataclass(frozen=True)
class Cursor:
    """一帧携带的事件游标；`seq` 为 None 表示这一帧不是事件帧。"""

    seq: int | None = None
    epoch: str = ""
    kind: str = ""


def parse_cursor(text: str) -> Cursor:
    """从上游帧里取 `params.seq` / `params.replay_epoch` / `params.type`。

    字段名与 iOS 侧 `InboundFrameKind.event` 完全一致（RPC.swift）：桥不引入
    第二套游标概念，客户端的水位可以直接拿来当查询参数。
    """
    try:
        msg = json.loads(text)
    except (TypeError, ValueError):
        return Cursor()
    if not isinstance(msg, dict):
        return Cursor()
    params = msg.get("params")
    if not isinstance(params, dict):
        return Cursor()
    seq = params.get("seq")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
        seq = None
    epoch = params.get("replay_epoch")
    kind = params.get("type")
    return Cursor(seq=seq,
                  epoch=epoch if isinstance(epoch, str) else "",
                  kind=kind if isinstance(kind, str) else "")


def parse_submit(text: str) -> tuple[str, str] | None:
    """认出 `prompt.submit`，返回 (session_id, submission_id)。

    只给桥记账用：在途提交是「断线后该不该让上游继续跑完」的唯一依据。
    """
    try:
        msg = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(msg, dict) or msg.get("method") != "prompt.submit":
        return None
    params = msg.get("params")
    if not isinstance(params, dict):
        return None
    session_id = params.get("session_id")
    submission_id = params.get("submission_id")
    if not isinstance(session_id, str) or not session_id:
        return None
    return session_id, submission_id if isinstance(submission_id, str) else ""


@dataclass
class PendingSubmit:
    session_id: str
    submission_id: str
    at: float
    # 是否已经看到过事件帧：看到就说明网关真的开始跑了（哪怕还没吐文字）。
    started: bool = False

    def to_public(self, now: float) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "submission_id": self.submission_id,
            "started": self.started,
            "age_s": round(max(0.0, now - self.at), 1),
        }


@dataclass
class _Frame:
    text: str
    seq: int | None
    epoch: str
    at: float
    size: int


@dataclass
class _Partition:
    frames: Deque[_Frame] = field(default_factory=deque)
    size: int = 0
    epoch: str = ""
    pendings: list[PendingSubmit] = field(default_factory=list)
    touched_at: float = 0.0


class DeviceBuffers:
    """按设备分区的有界帧环 + 在途提交账本。线程安全，只在内存。"""

    def __init__(self, *, frame_limit: int = FRAME_LIMIT, byte_limit: int = BYTE_LIMIT,
                 ttl: float = BUFFER_TTL_SECONDS, device_limit: int = DEVICE_LIMIT) -> None:
        self.frame_limit = max(1, frame_limit)
        self.byte_limit = max(1024, byte_limit)
        self.ttl = max(1.0, ttl)
        self.device_limit = max(1, device_limit)
        self._lock = threading.RLock()
        self._parts: dict[str, _Partition] = {}
        # 计数只给诊断用，不含任何帧内容。
        self.recorded = 0
        self.dropped = 0
        self.replayed = 0

    # ---- 写入 ----
    def record(self, device_id: str, text: str, *, now: float | None = None) -> None:
        """记一帧。**先记账再发给手机**：手机可能恰好在这一行之后断掉。"""
        if not device_id or not isinstance(text, str) or not text:
            return
        clock = time.time() if now is None else now
        cursor = parse_cursor(text)
        with self._lock:
            self._prune(clock)
            part = self._partition(device_id, clock)
            part.touched_at = clock
            if cursor.seq is not None:
                if part.epoch and cursor.epoch and part.epoch != cursor.epoch:
                    # 上游换了一代游标：旧帧对新的 seq 没有意义，留着反而会
                    # 把「上一代」的增量回放进新会话。这里清空而不是混着存。
                    part.frames.clear()
                    part.size = 0
                if cursor.epoch:
                    part.epoch = cursor.epoch
                for pending in part.pendings:
                    pending.started = True
                if cursor.kind in RUN_END_TYPES:
                    # 这一轮已经收尾：宽限期不必再空等满，上游可以收工了。
                    part.pendings.clear()
            size = len(text.encode("utf-8", "ignore"))
            part.frames.append(_Frame(text=text, seq=cursor.seq, epoch=cursor.epoch,
                                      at=clock, size=size))
            part.size += size
            self.recorded += 1
            while part.frames and (len(part.frames) > self.frame_limit
                                   or part.size > self.byte_limit):
                old = part.frames.popleft()
                part.size -= old.size
                self.dropped += 1

    def note_submit(self, device_id: str, session_id: str, submission_id: str,
                    *, now: float | None = None) -> None:
        if not device_id or not session_id:
            return
        clock = time.time() if now is None else now
        with self._lock:
            self._prune(clock)
            part = self._partition(device_id, clock)
            part.pendings.append(PendingSubmit(session_id=session_id,
                                               submission_id=submission_id, at=clock))
            del part.pendings[:-PENDING_MAX]

    # ---- 读取 ----
    def has_pending(self, device_id: str, *, now: float | None = None) -> bool:
        """这台设备有没有「刚发出去、还没跑完」的提交。

        只用于一个决定：手机断开时要不要让上游再多活一会儿把这一轮跑完。
        """
        clock = time.time() if now is None else now
        with self._lock:
            self._prune(clock)
            part = self._parts.get(device_id)
            return bool(part and part.pendings)

    def replay(self, device_id: str, *, epoch: str = "", after_seq: int = 0,
               limit: int = REPLAY_MAX, now: float | None = None) -> dict[str, Any]:
        """取回 `seq > after_seq` 的帧（按记录顺序）。

        返回值刻意做成「描述 + 数据」两段：客户端先看 `epoch_match` / `has_more`
        决定是直接用、还是回退到上游 `snapshot_required` 重建，避免拿到半段帧
        当成完整增量用。
        """
        clock = time.time() if now is None else now
        cap = max(1, min(int(limit or REPLAY_MAX), REPLAY_MAX))
        floor = after_seq if isinstance(after_seq, int) and not isinstance(after_seq, bool) else 0
        with self._lock:
            self._prune(clock)
            part = self._parts.get(device_id)
            empty = {"frames": [], "epoch_match": True, "from": None, "to": None,
                     "buffered": 0, "has_more": False, "pending": []}
            if part is None or not part.frames:
                if part is not None:
                    empty["pending"] = [p.to_public(clock) for p in part.pendings]
                return empty
            if epoch and part.epoch and epoch != part.epoch:
                # 上游换代了：这一段水位对不上，让客户端走全量重建。
                return {"frames": [], "epoch_match": False, "from": None, "to": None,
                        "buffered": len(part.frames), "has_more": False,
                        "pending": [p.to_public(clock) for p in part.pendings]}
            candidates = [f for f in part.frames if f.seq is not None and f.seq > floor]
            chosen = candidates[:cap]
            payload = []
            for frame in chosen:
                try:
                    payload.append(json.loads(frame.text))
                except (TypeError, ValueError):
                    continue
            self.replayed += len(payload)
            return {
                "frames": payload,
                "epoch_match": True,
                "from": chosen[0].seq if chosen else None,
                "to": chosen[-1].seq if chosen else None,
                "buffered": len(part.frames),
                "has_more": len(candidates) > len(chosen),
                "pending": [p.to_public(clock) for p in part.pendings],
            }

    def snapshot(self) -> dict[str, Any]:
        """诊断快照：只有计数与年龄，绝不含帧内容。"""
        clock = time.time()
        with self._lock:
            self._prune(clock)
            parts = []
            for device_id, part in self._parts.items():
                parts.append({
                    "device": device_id[:8],
                    "frames": len(part.frames),
                    "bytes": part.size,
                    "idle_s": round(max(0.0, clock - part.touched_at), 1),
                    "pending": len(part.pendings),
                })
            return {
                "devices": len(self._parts),
                "frames": sum(item["frames"] for item in parts),
                "bytes": sum(item["bytes"] for item in parts),
                "pending": sum(item["pending"] for item in parts),
                "recorded": self.recorded,
                "dropped": self.dropped,
                "replayed": self.replayed,
                "parts": parts,
            }

    # ---- 内部 ----
    def _partition(self, device_id: str, clock: float) -> _Partition:
        part = self._parts.get(device_id)
        if part is None:
            part = _Partition(touched_at=clock)
            self._parts[device_id] = part
        # 设备数超上限：挤掉最久没动的（含它自己的帧与提交）。
        while len(self._parts) > self.device_limit:
            oldest = min(self._parts, key=lambda key: self._parts[key].touched_at)
            if oldest == device_id:
                # 当前设备比别的旧也要留：它正在被写。
                others = [k for k in self._parts if k != device_id]
                if not others:
                    break
                oldest = min(others, key=lambda key: self._parts[key].touched_at)
            self._parts.pop(oldest, None)
        return part

    def _prune(self, clock: float) -> None:
        cutoff = clock - self.ttl
        for device_id in list(self._parts):
            part = self._parts[device_id]
            while part.frames and part.frames[0].at < cutoff:
                old = part.frames.popleft()
                part.size -= old.size
            part.pendings = [p for p in part.pendings
                             if clock - p.at < PENDING_TTL_SECONDS]
            if not part.frames and not part.pendings and part.touched_at < cutoff:
                self._parts.pop(device_id, None)
