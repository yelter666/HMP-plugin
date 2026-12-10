"""补帧缓冲的单测：有界、分设备、游标语义、不存正文。

这一组钉的是「断线之后还能不能找回那几帧」——所以每条用例都在验边界，
而不是验 happy path：超帧数、超字节、过期、换 replay_epoch、别的设备来取。
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hermes_companion import buffers as B  # noqa: E402


def event(seq: int, text: str = "x", *, epoch: str = "epoch-1", kind: str = "message.delta") -> str:
    return json.dumps({
        "jsonrpc": "2.0", "method": "event",
        "params": {"type": kind, "payload": {"text": text},
                   "seq": seq, "replay_epoch": epoch},
    })


class ParseTest(unittest.TestCase):
    def test_reads_seq_and_epoch_and_type(self):
        cursor = B.parse_cursor(event(7, epoch="e-9", kind="message.complete"))
        self.assertEqual(cursor.seq, 7)
        self.assertEqual(cursor.epoch, "e-9")
        self.assertEqual(cursor.kind, "message.complete")

    def test_non_event_frames_carry_no_cursor(self):
        self.assertIsNone(B.parse_cursor('{"jsonrpc":"2.0","id":1,"result":{}}').seq)
        self.assertIsNone(B.parse_cursor("not json").seq)
        # bool 是 int 的子类：`seq: true` 不能当成 1
        self.assertIsNone(B.parse_cursor(json.dumps({"params": {"seq": True}})).seq)

    def test_parse_submit_only_accepts_prompt_submit(self):
        frame = json.dumps({"method": "prompt.submit",
                            "params": {"session_id": "s1", "submission_id": "u1"}})
        self.assertEqual(B.parse_submit(frame), ("s1", "u1"))
        self.assertIsNone(B.parse_submit(json.dumps({"method": "session.list", "params": {}})))
        self.assertIsNone(B.parse_submit(json.dumps({"method": "prompt.submit", "params": {}})))


class BufferTest(unittest.TestCase):
    def test_replay_returns_only_frames_after_the_cursor(self):
        buf = B.DeviceBuffers()
        for seq in (3, 4, 5):
            buf.record("dev-a", event(seq), now=100.0 + seq)
        result = buf.replay("dev-a", epoch="epoch-1", after_seq=4, now=200.0)
        self.assertTrue(result["epoch_match"])
        self.assertEqual([f["params"]["seq"] for f in result["frames"]], [5])
        self.assertEqual(result["from"], 5)
        self.assertEqual(result["to"], 5)

    def test_replay_is_partitioned_by_device(self):
        buf = B.DeviceBuffers()
        buf.record("dev-a", event(1), now=10.0)
        buf.record("dev-b", event(2), now=11.0)
        self.assertEqual(buf.replay("dev-b", after_seq=0, now=20.0)["frames"][0]["params"]["seq"], 2)
        self.assertEqual(buf.replay("dev-c", after_seq=0, now=20.0)["frames"], [])

    def test_epoch_switch_drops_old_frames(self):
        buf = B.DeviceBuffers()
        buf.record("dev-a", event(1, epoch="epoch-1"), now=10.0)
        buf.record("dev-a", event(9, epoch="epoch-2"), now=11.0)
        result = buf.replay("dev-a", epoch="epoch-2", after_seq=0, now=20.0)
        self.assertEqual([f["params"]["seq"] for f in result["frames"]], [9],
                         "换代之后旧游标的帧不能混进来")

    def test_client_cursor_from_old_epoch_is_refused(self):
        buf = B.DeviceBuffers()
        buf.record("dev-a", event(5, epoch="epoch-2"), now=10.0)
        result = buf.replay("dev-a", epoch="epoch-1", after_seq=0, now=20.0)
        self.assertFalse(result["epoch_match"], "对不上就别给帧，让客户端走全量重建")
        self.assertEqual(result["frames"], [])

    def test_frames_are_bounded_by_count(self):
        buf = B.DeviceBuffers(frame_limit=5)
        for seq in range(1, 20):
            buf.record("dev-a", event(seq), now=float(seq))
        result = buf.replay("dev-a", after_seq=0, limit=100, now=100.0)
        self.assertEqual(len(result["frames"]), 5)
        self.assertEqual(result["frames"][-1]["params"]["seq"], 19, "留下的是最新的")
        self.assertEqual(result["buffered"], 5)

    def test_frames_are_bounded_by_bytes(self):
        buf = B.DeviceBuffers(frame_limit=1000, byte_limit=2048)
        for seq in range(1, 40):
            buf.record("dev-a", event(seq, text="z" * 200), now=float(seq))
        result = buf.replay("dev-a", after_seq=0, limit=100, now=100.0)
        total = sum(len(json.dumps(f, ensure_ascii=False).encode()) for f in result["frames"])
        self.assertLessEqual(total, 2048 + 400, "字节上限要生效（单帧略超也允许）")
        self.assertLess(len(result["frames"]), 40)

    def test_expired_frames_are_pruned(self):
        buf = B.DeviceBuffers(ttl=10.0)
        buf.record("dev-a", event(1), now=100.0)
        self.assertEqual(buf.replay("dev-a", after_seq=0, now=105.0)["frames"][0]["params"]["seq"], 1)
        self.assertEqual(buf.replay("dev-a", after_seq=0, now=200.0)["frames"], [])

    def test_has_more_when_limit_cuts_the_tail(self):
        buf = B.DeviceBuffers()
        for seq in (1, 2, 3):
            buf.record("dev-a", event(seq), now=float(seq))
        result = buf.replay("dev-a", after_seq=0, limit=2, now=10.0)
        self.assertTrue(result["has_more"])
        self.assertEqual(len(result["frames"]), 2)


class PendingSubmitTest(unittest.TestCase):
    def test_event_frame_marks_submit_started(self):
        buf = B.DeviceBuffers()
        buf.note_submit("dev-a", "s1", "u1", now=10.0)
        self.assertTrue(buf.has_pending("dev-a", now=11.0))
        buf.record("dev-a", event(1), now=12.0)
        pending = buf.replay("dev-a", after_seq=0, now=13.0)["pending"]
        self.assertTrue(pending[0]["started"])

    def test_run_end_clears_pending(self):
        buf = B.DeviceBuffers()
        buf.note_submit("dev-a", "s1", "u1", now=10.0)
        buf.record("dev-a", event(1), now=11.0)
        buf.record("dev-a", event(2, kind="message.complete"), now=12.0)
        self.assertFalse(buf.has_pending("dev-a", now=13.0),
                         "这一轮收尾后宽限期不该再空等")

    def test_pending_expires(self):
        buf = B.DeviceBuffers()
        buf.note_submit("dev-a", "s1", "u1", now=10.0)
        self.assertFalse(buf.has_pending("dev-a", now=10.0 + B.PENDING_TTL_SECONDS + 1))

    def test_pending_is_bounded(self):
        buf = B.DeviceBuffers()
        for index in range(B.PENDING_MAX + 3):
            buf.note_submit("dev-a", "s1", f"u{index}", now=float(index))
        pending = buf.replay("dev-a", after_seq=0, now=100.0)["pending"]
        self.assertEqual(len(pending), B.PENDING_MAX)
        self.assertEqual(pending[-1]["submission_id"], f"u{B.PENDING_MAX + 2}")


class SnapshotTest(unittest.TestCase):
    def test_snapshot_holds_counts_only(self):
        buf = B.DeviceBuffers()
        # snapshot 用的是真实时钟（诊断在线上跑，没有注入时间的地方），
        # 所以这里必须用 time.time()，拿假时间会被 TTL 直接清掉。
        buf.record("dev-secret", event(1, text="用户内容不该出现在诊断里"))
        text = json.dumps(buf.snapshot(), ensure_ascii=False)
        self.assertNotIn("用户内容", text)
        self.assertNotIn("dev-secret", text, "设备只留短前缀，别把完整 id 写进诊断")
        self.assertIn('"frames": 1', text)


if __name__ == "__main__":
    unittest.main()
