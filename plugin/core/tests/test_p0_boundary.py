"""P0 转发方法的参数边界矩阵：正常 / 边界 / 非法。

为什么单列一组：`test_proxy.py` 钉的是「白名单与净化是否生效」，
这里钉的是「每个字段的边界在哪、越界时回哪个错误码」。两者混在一起时，
一条边界 bug 会被「反正被拒了」的断言掩盖 —— 拒的理由不对，客户端就没法
给出可操作的文案，用户只看到「请求失败」。

约定（与 proxy.py 一致）：
- BRIDGE_BAD_ARG  参数类型/形状不对
- BRIDGE_BAD_CWD  工作区不是绝对路径或含 ..
- BRIDGE_YOLO_DISABLED  主机没允许完全放行
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hermes_companion.proxy import RpcPolicy, Stats  # noqa: E402


def call(policy: RpcPolicy, method: str, params, *, request_id: str = "1"):
    raw = json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
    verdict = policy.inspect_client(raw)
    outbound = json.loads(verdict.outbound) if verdict.outbound else None
    return verdict, outbound


def error_code(verdict) -> str:
    frame = verdict.frame or {}
    return (frame.get("error") or {}).get("data", {}).get("code", "")


class CreateBoundary(unittest.TestCase):
    def setUp(self) -> None:
        self.stats = Stats()
        self.policy = RpcPolicy(self.stats)

    # ---- 正常 ----
    def test_minimal_create_forces_safe_defaults(self):
        verdict, out = call(self.policy, "session.create", {})
        self.assertTrue(verdict.forward)
        params = out["params"]
        self.assertEqual(params["source"], "gui")
        self.assertEqual(params["client"]["kind"], "mobile")
        self.assertIs(params["yolo"], False)

    def test_full_create_keeps_every_legal_field(self):
        verdict, out = call(self.policy, "session.create", {
            "cwd": "/Users/demo/work",
            "model": "gpt-5.1",
            "provider": "openai",
            "reasoning": "high",
            "title": "复盘",
            "request_id": "req-1",
            "toolsets": ["shell", "files"],
            "max_turns": 12,
        })
        self.assertTrue(verdict.forward)
        params = out["params"]
        for key, value in (("cwd", "/Users/demo/work"), ("model", "gpt-5.1"),
                           ("provider", "openai"), ("reasoning", "high"),
                           ("title", "复盘"), ("request_id", "req-1"),
                           ("max_turns", 12)):
            self.assertEqual(params[key], value)
        self.assertEqual(params["toolsets"], ["shell", "files"])

    def test_dangerous_keys_are_scrubbed(self):
        verdict, out = call(self.policy, "session.create", {
            "api_key": "sk-live", "base_url": "http://evil", "client_env": {"A": "B"},
            "ignore_rules": True, "ignore_user_config": True, "pass_session_id": "x",
        })
        self.assertTrue(verdict.forward)
        params = out["params"]
        for key in ("api_key", "base_url", "client_env", "ignore_rules",
                    "ignore_user_config", "pass_session_id"):
            self.assertNotIn(key, params, f"{key} 必须被剥掉")

    # ---- 边界 ----
    def test_cwd_must_be_absolute(self):
        for bad in ("relative/dir", "./x", "", "   ", 42):
            verdict, _ = call(self.policy, "session.create", {"cwd": bad})
            self.assertFalse(verdict.forward, f"cwd={bad!r} 不该放行")
            self.assertIn(error_code(verdict), ("BRIDGE_BAD_CWD", "BRIDGE_BAD_ARG"))

    def test_cwd_rejects_parent_traversal(self):
        for bad in ("/Users/demo/../../etc", "/..", "/Users/../.."):
            verdict, _ = call(self.policy, "session.create", {"cwd": bad})
            self.assertFalse(verdict.forward, f"cwd={bad!r} 不该放行")
            self.assertEqual(error_code(verdict), "BRIDGE_BAD_CWD")

    def test_cwd_allows_dotted_directory_names(self):
        """`..` 只按路径段判断：`/Users/demo/..cache` 是合法目录名。"""
        verdict, out = call(self.policy, "session.create", {"cwd": "/Users/demo/..cache"})
        self.assertTrue(verdict.forward)
        self.assertEqual(out["params"]["cwd"], "/Users/demo/..cache")

    def test_text_field_length_limit_is_inclusive(self):
        ok = "m" * 256
        verdict, out = call(self.policy, "session.create", {"model": ok})
        self.assertTrue(verdict.forward)
        self.assertEqual(out["params"]["model"], ok)

        verdict, _ = call(self.policy, "session.create", {"model": "m" * 257})
        self.assertFalse(verdict.forward)
        self.assertEqual(error_code(verdict), "BRIDGE_BAD_ARG")

    def test_toolsets_accepts_64_and_rejects_65(self):
        verdict, _ = call(self.policy, "session.create", {"toolsets": ["t"] * 64})
        self.assertTrue(verdict.forward)

        verdict, _ = call(self.policy, "session.create", {"toolsets": ["t"] * 65})
        self.assertFalse(verdict.forward)
        self.assertEqual(error_code(verdict), "BRIDGE_BAD_ARG")

    def test_toolsets_rejects_non_list_and_bad_items(self):
        for bad in ("shell", {"shell": True}, [1], [""], [None]):
            verdict, _ = call(self.policy, "session.create", {"toolsets": bad})
            self.assertFalse(verdict.forward, f"toolsets={bad!r} 不该放行")

    def test_max_turns_accepts_int(self):
        verdict, out = call(self.policy, "session.create", {"max_turns": 0})
        self.assertTrue(verdict.forward)
        self.assertEqual(out["params"]["max_turns"], 0)

    def test_max_turns_rejects_bool(self):
        verdict, _ = call(self.policy, "session.create", {"max_turns": True})
        self.assertFalse(verdict.forward)
        self.assertEqual(error_code(verdict), "BRIDGE_BAD_ARG")

    def test_max_turns_numeric_string_is_coerced_to_int(self):
        """数字串按整数收下并转成本地 int：上游对 string 会判 invalid_params，
        而旧客户端（含桌面端复用同一净化层的路径）确实会传 "12"。"""
        verdict, out = call(self.policy, "session.create", {"max_turns": "12"})
        self.assertTrue(verdict.forward)
        self.assertEqual(out["params"]["max_turns"], 12)
        self.assertIsInstance(out["params"]["max_turns"], int)

    def test_max_turns_rejects_non_numeric_string(self):
        """`"abc"` 以前被原样透传，上游回 4001 invalid_params，
        手机只看到一句「请求失败」，不知道是哪个字段错了。"""
        for bad in ("abc", "1.5", "", "-", " "):
            verdict, _ = call(self.policy, "session.create", {"max_turns": bad})
            self.assertFalse(verdict.forward, f"max_turns={bad!r} 不该透传给上游")
            self.assertEqual(error_code(verdict), "BRIDGE_BAD_ARG")

    def test_max_turns_rejects_list(self):
        verdict, _ = call(self.policy, "session.create", {"max_turns": [1]})
        self.assertFalse(verdict.forward)

    # ---- 权限档位 ----
    def test_safe_mode_forces_yolo_off(self):
        verdict, out = call(self.policy, "session.create", {"safe_mode": True, "yolo": True})
        self.assertTrue(verdict.forward)
        self.assertIs(out["params"]["safe_mode"], True)
        self.assertIs(out["params"]["yolo"], False)

    def test_yolo_needs_host_permission(self):
        verdict, _ = call(self.policy, "session.create", {"yolo": True})
        self.assertFalse(verdict.forward)
        self.assertEqual(error_code(verdict), "BRIDGE_YOLO_DISABLED")

        allowed = RpcPolicy(allow_yolo=True)
        verdict, out = call(allowed, "session.create", {"yolo": True})
        self.assertTrue(verdict.forward)
        self.assertIs(out["params"]["yolo"], True)

    def test_client_cannot_spoof_source_or_identity(self):
        verdict, out = call(self.policy, "session.create",
                            {"source": "tool", "client": {"name": "x", "kind": "cli"}})
        self.assertTrue(verdict.forward)
        self.assertEqual(out["params"]["source"], "gui")
        self.assertEqual(out["params"]["client"]["kind"], "mobile")

    def test_missing_params_is_refused(self):
        raw = json.dumps({"jsonrpc": "2.0", "id": "1", "method": "session.create"})
        verdict = self.policy.inspect_client(raw)
        self.assertFalse(verdict.forward)
        self.assertEqual(error_code(verdict), "BRIDGE_BAD_ARG")

    def test_params_must_be_object(self):
        verdict, _ = call(self.policy, "session.create", ["/tmp"])
        self.assertFalse(verdict.forward)
        self.assertEqual(error_code(verdict), "BRIDGE_BAD_ARG")


class InterruptBoundary(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = RpcPolicy()

    def test_requires_integer_generation(self):
        for bad in (None, "1", 1.0, True, [1]):
            verdict, _ = call(self.policy, "session.interrupt",
                              {"session_id": "s1", "execution_generation": bad})
            self.assertFalse(verdict.forward, f"generation={bad!r} 不该放行")

    def test_accepts_zero_generation(self):
        verdict, out = call(self.policy, "session.interrupt",
                            {"session_id": "s1", "execution_generation": 0})
        self.assertTrue(verdict.forward)
        self.assertEqual(out["params"]["execution_generation"], 0)

    def test_resume_flag_is_dropped(self):
        verdict, out = call(self.policy, "session.interrupt",
                            {"session_id": "s1", "execution_generation": 3, "resume": True})
        self.assertTrue(verdict.forward)
        self.assertNotIn("resume", out["params"])

    def test_session_id_length_limit(self):
        verdict, _ = call(self.policy, "session.interrupt",
                          {"session_id": "s" * 129, "execution_generation": 1})
        self.assertFalse(verdict.forward)
        self.assertEqual(error_code(verdict), "BRIDGE_BAD_ARG")

    def test_session_id_cannot_be_blank(self):
        verdict, _ = call(self.policy, "session.interrupt",
                          {"session_id": "   ", "execution_generation": 1})
        self.assertFalse(verdict.forward)


class DeleteAndCloseBoundary(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = RpcPolicy()

    def test_only_session_id_and_profile_survive(self):
        for method in ("session.close", "session.delete"):
            verdict, out = call(self.policy, method, {
                "session_id": "stored-1", "profile": "other", "sessions_dir": "/tmp/x",
                "force": True,
            })
            self.assertTrue(verdict.forward, method)
            self.assertEqual(set(out["params"]), {"session_id", "profile"}, method)

    def test_blank_session_id_is_refused(self):
        for method in ("session.close", "session.delete"):
            verdict, _ = call(self.policy, method, {"session_id": ""})
            self.assertFalse(verdict.forward, method)
            self.assertEqual(error_code(verdict), "BRIDGE_BAD_ARG", method)

    def test_numeric_session_id_is_refused(self):
        """宿主 id 一定是字符串；数字被收下只会在上游变成一条更难懂的错误。"""
        verdict, _ = call(self.policy, "session.delete", {"session_id": 123})
        self.assertFalse(verdict.forward)


class ResumeAndListBoundary(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = RpcPolicy()

    def test_resume_drops_fields_gateway_rejects(self):
        verdict, out = call(self.policy, "session.resume", {
            "session_id": "s1", "inline_images": [1], "lazy": True,
        })
        self.assertTrue(verdict.forward)
        self.assertEqual(out["params"], {"session_id": "s1"})

    def test_resume_keeps_unknown_legal_fields(self):
        """归一化只删已知会被拒的两个字段，其余原样交给上游判。"""
        verdict, out = call(self.policy, "session.resume",
                            {"session_id": "s1", "cursor": 7, "replay_epoch": "e1"})
        self.assertTrue(verdict.forward)
        self.assertEqual(out["params"]["cursor"], 7)
        self.assertEqual(out["params"]["replay_epoch"], "e1")

    def test_list_without_params_defaults_to_stored(self):
        raw = json.dumps({"jsonrpc": "2.0", "id": "1", "method": "session.list"})
        verdict = self.policy.inspect_client(raw)
        self.assertTrue(verdict.forward)
        self.assertEqual(json.loads(verdict.outbound)["params"], {"scope": "stored"})

    def test_list_limit_boundaries(self):
        for good in (1, 200):
            verdict, out = call(self.policy, "session.list", {"limit": good})
            self.assertTrue(verdict.forward)
            self.assertEqual(out["params"]["limit"], good, f"limit={good} 不该被改")

        for bad in (0, -1, 201, 10_000, True, "10", 3.5, None):
            verdict, out = call(self.policy, "session.list", {"limit": bad})
            self.assertTrue(verdict.forward, f"limit={bad!r} 应被夹到默认值而不是拒绝")
            self.assertEqual(out["params"]["limit"], 60, f"limit={bad!r} 应夹到 60")

    def test_list_keeps_explicit_scope(self):
        verdict, out = call(self.policy, "session.list", {"scope": "live"})
        self.assertTrue(verdict.forward)
        self.assertEqual(out["params"]["scope"], "live")


class GenericFrames(unittest.TestCase):
    def setUp(self) -> None:
        self.stats = Stats()
        self.policy = RpcPolicy(self.stats)

    def test_allowed_method_forwards_verbatim(self):
        raw = json.dumps({"jsonrpc": "2.0", "id": "9", "method": "prompt.submit",
                          "params": {"session_id": "s", "text": "hi", "submission_id": "u"}})
        verdict = self.policy.inspect_client(raw)
        self.assertTrue(verdict.forward)
        self.assertEqual(json.loads(verdict.outbound)["params"]["text"], "hi")

    def test_denied_frame_carries_actionable_error(self):
        verdict, _ = call(self.policy, "config.write", {"path": "/x"})
        self.assertEqual(verdict.action, "deny")
        error = verdict.frame["error"]
        self.assertEqual(error["code"], -32601)
        self.assertEqual(error["data"]["code"], "BRIDGE_METHOD_DENIED")
        self.assertEqual(error["data"]["method"], "config.write")
        self.assertIn("修改主机配置", error["message"])

    def test_notification_for_denied_method_is_dropped_without_frame(self):
        raw = json.dumps({"jsonrpc": "2.0", "method": "config.write"})
        verdict = self.policy.inspect_client(raw)
        self.assertEqual(verdict.action, "drop")
        self.assertIsNone(verdict.frame)

    def test_counters_track_denials(self):
        call(self.policy, "config.write", {})
        call(self.policy, "session.create", {"api_key": "x"})
        snapshot = self.stats.snapshot()
        self.assertEqual(snapshot["denied"], 1)
        self.assertGreaterEqual(snapshot["scrubbed"], 1)

    def test_forged_response_is_dropped(self):
        raw = json.dumps({"jsonrpc": "2.0", "id": "42", "result": {}})
        verdict = self.policy.inspect_client(raw)
        self.assertEqual(verdict.action, "drop")

    def test_response_id_types_do_not_collide(self):
        self.policy.inspect_server(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "approval.ask"}))
        verdict = self.policy.inspect_client(json.dumps({"jsonrpc": "2.0", "id": "1", "result": {}}))
        self.assertEqual(verdict.action, "drop", "数字 1 与字符串 \"1\" 不是同一个请求")


if __name__ == "__main__":
    unittest.main()
