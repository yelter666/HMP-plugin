"""建任务 / 终止任务 的参数净化单测。

这两条是「手机能操作主机」的入口，所以每条净化规则都要有独立断言：
剥掉什么、强制什么、什么情况整单拒绝。
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hermes_companion.proxy import RpcPolicy, Stats  # noqa: E402


def req(method: str, params=None, rid=1) -> str:
    frame = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        frame["params"] = params
    return json.dumps(frame)


class CreateSanitizeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.stats = Stats()
        self.policy = RpcPolicy(self.stats)

    def _params(self, **extra):
        base = {"cwd": "/Users/me/project", "model": "gpt-5", "title": "手机建的任务"}
        base.update(extra)
        return base

    def _forwarded(self, **extra) -> dict:
        verdict = self.policy.inspect_client(req("session.create", self._params(**extra)))
        self.assertTrue(verdict.forward, verdict.reason)
        self.assertIsNotNone(verdict.outbound, "净化后必须转发改写版本，而不是原帧")
        return json.loads(verdict.outbound)["params"]

    def test_secrets_are_stripped(self):
        params = self._forwarded(api_key="sk-live-should-never-pass",
                                 base_url="https://attacker.example",
                                 client_env={"PATH": "/tmp/evil"})
        self.assertNotIn("api_key", params)
        self.assertNotIn("base_url", params)
        self.assertNotIn("client_env", params)
        self.assertNotIn("sk-live", json.dumps(params))

    def test_host_safety_flags_are_stripped(self):
        params = self._forwarded(ignore_rules=True, ignore_user_config=True,
                                 accept_hooks=True, pass_session_id=True)
        for key in ("ignore_rules", "ignore_user_config", "accept_hooks", "pass_session_id"):
            self.assertNotIn(key, params)

    def test_source_and_client_are_forced(self):
        params = self._forwarded(source="mobile", client={"name": "x", "kind": "cli"})
        # 'mobile' 不在上游 Literal 里；'tool'/'oneshot' 会被列表过滤，所以固定 gui
        self.assertEqual(params["source"], "gui")
        # 身份改用 client 声明，这是契约里唯一的「自报家门」字段
        self.assertEqual(params["client"]["kind"], "mobile")
        self.assertEqual(params["client"]["name"], "hermes-mobile")

    def test_workspace_and_model_survive(self):
        params = self._forwarded(toolsets=["files", "terminal"], reasoning="high", max_turns=12)
        self.assertEqual(params["cwd"], "/Users/me/project")
        self.assertEqual(params["model"], "gpt-5")
        self.assertEqual(params["title"], "手机建的任务")
        self.assertEqual(params["toolsets"], ["files", "terminal"])
        self.assertEqual(params["max_turns"], 12)

    def test_relative_cwd_is_refused(self):
        verdict = self.policy.inspect_client(
            req("session.create", {"cwd": "relative/path", "title": "x"}))
        self.assertEqual(verdict.action, "deny")
        self.assertEqual(verdict.frame["error"]["data"]["code"], "BRIDGE_BAD_CWD")

    def test_traversal_cwd_is_refused(self):
        verdict = self.policy.inspect_client(
            req("session.create", {"cwd": "/Users/me/../../etc", "title": "x"}))
        self.assertEqual(verdict.action, "deny")

    def test_yolo_refused_by_default(self):
        verdict = self.policy.inspect_client(req("session.create", self._params(yolo=True)))
        self.assertEqual(verdict.action, "deny")
        self.assertEqual(verdict.frame["error"]["data"]["code"], "BRIDGE_YOLO_DISABLED")
        self.assertIn("完全放行", verdict.frame["error"]["message"])

    def test_yolo_allowed_when_host_opted_in(self):
        policy = RpcPolicy(self.stats, allow_yolo=True)
        verdict = policy.inspect_client(req("session.create", self._params(yolo=True)))
        self.assertTrue(verdict.forward)
        self.assertTrue(json.loads(verdict.outbound)["params"]["yolo"])

    def test_safe_mode_beats_yolo(self):
        # 同时传两个时选更保守的那个，而不是让客户端靠字段顺序碰运气
        params = self._forwarded(safe_mode=True, yolo=True)
        self.assertTrue(params["safe_mode"])
        self.assertFalse(params["yolo"])

    def test_scrub_is_counted_not_logged(self):
        self._forwarded(api_key="sk-1", base_url="https://x")
        self.assertEqual(self.stats.snapshot()["scrubbed"], 2)
        self.assertNotIn("sk-1", json.dumps(self.stats.snapshot()))


class InterruptSanitizeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = RpcPolicy(Stats())

    def test_minimal_shape(self):
        verdict = self.policy.inspect_client(req(
            "session.interrupt", {"session_id": "s-1", "execution_generation": 4, "resume": True}))
        self.assertTrue(verdict.forward)
        params = json.loads(verdict.outbound)["params"]
        self.assertEqual(params, {"session_id": "s-1", "execution_generation": 4})
        # resume=true 会让任务变「暂停、等调用方续跑」，手机没这个能力
        self.assertNotIn("resume", params)

    def test_generation_must_be_int(self):
        for bad in ("4", 4.0, True, None):
            verdict = self.policy.inspect_client(req(
                "session.interrupt", {"session_id": "s-1", "execution_generation": bad}))
            self.assertEqual(verdict.action, "deny", f"{bad!r} 不该被接受")
            self.assertEqual(verdict.frame["error"]["data"]["code"], "BRIDGE_BAD_ARG")

    def test_missing_session_id_refused(self):
        verdict = self.policy.inspect_client(req(
            "session.interrupt", {"execution_generation": 1}))
        self.assertEqual(verdict.action, "deny")


if __name__ == "__main__":
    unittest.main()
