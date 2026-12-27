"""转发策略单测：白名单的每一条判断都要能被举例证明。"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hermes_companion.proxy import ALLOWED_METHODS, RpcPolicy, Stats  # noqa: E402


def req(method: str, rid=1, params=None) -> str:
    frame = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        frame["params"] = params
    return json.dumps(frame)


class ClientFrameTest(unittest.TestCase):
    def setUp(self) -> None:
        self.stats = Stats()
        self.policy = RpcPolicy(self.stats)

    def test_allowed_methods_pass(self):
        for method in ("session.list", "client.capabilities", "prompt.submit",
                       "session.events.since", "approval.respond"):
            self.assertTrue(self.policy.inspect_client(req(method)).forward, method)
        # 提示词增强用一次性模型调用：参数须原样透传，不能被当成未知方法拒掉。
        # 放行时 frame 为 None（表示「按原帧转发」），不是改写后的新帧。
        oneshot = req("llm.oneshot", params={"instructions": "改写", "input": "原文"})
        self.assertTrue(self.policy.inspect_client(oneshot).forward)
        # 删除三步必须带 session_id；桥会在本地先做参数校验再放行。
        for method in ("session.interrupt", "session.close", "session.delete"):
            params = {"session_id": "x", "execution_generation": 0}
            self.assertTrue(self.policy.inspect_client(req(method, params=params)).forward, method)

    def test_config_write_denied_with_rpc_error(self):
        verdict = self.policy.inspect_client(req("config.write", rid=9, params={"a": 1}))
        self.assertEqual(verdict.action, "deny")
        err = verdict.frame["error"]
        self.assertEqual(err["code"], -32601)
        self.assertEqual(verdict.frame["id"], 9, "必须带回原 id，手机才能把错误配对到请求")
        self.assertEqual(err["data"]["code"], "BRIDGE_METHOD_DENIED")
        self.assertIn("配置", err["message"], "拒绝理由要说人话")

    def test_denied_notification_is_dropped_without_reply(self):
        verdict = self.policy.inspect_client(json.dumps({"jsonrpc": "2.0", "method": "terminal.write"}))
        self.assertEqual(verdict.action, "drop")

    def test_unknown_method_denied(self):
        self.assertEqual(self.policy.inspect_client(req("whatever.custom")).action, "deny")

    def test_whitelist_has_no_prefix_wildcard_leak(self):
        # 防止有人日后加个 startswith 兜底：这些变体都不在清单里
        for method in ("session.listX", "session.list.evil", "prompt.submitAll", "approval.respond.extra"):
            self.assertNotIn(method, ALLOWED_METHODS)
            self.assertEqual(self.policy.inspect_client(req(method)).action, "deny", method)

    def test_response_only_allowed_after_server_request(self):
        # 宿主没问过的问题，客户端不能凭空回执
        forged = json.dumps({"jsonrpc": "2.0", "id": 77, "result": {"choice": "allow"}})
        self.assertEqual(self.policy.inspect_client(forged).action, "drop")

        # 宿主发起 id=77 的请求后，回执才放行
        self.policy.inspect_server(json.dumps({"jsonrpc": "2.0", "id": 77,
                                               "method": "approval.request", "params": {}}))
        self.assertEqual(self.policy.inspect_client(forged).action, "forward")
        # 用完即失效（一次性）
        self.assertEqual(self.policy.inspect_client(forged).action, "drop")

    def test_response_id_type_is_not_confused(self):
        self.policy.inspect_server(json.dumps({"id": 1, "method": "approval.request"}))
        self.assertEqual(self.policy.inspect_client(json.dumps({"id": "1", "result": {}})).action,
                         "drop", "字符串 '1' 与数字 1 不是同一个请求")

    def test_malformed_and_empty_dropped(self):
        for raw in ("not json", "[]", "123", "null"):
            self.assertEqual(self.policy.inspect_client(raw).action, "drop", raw)

    def test_pending_table_is_bounded(self):
        for i in range(600):
            self.policy.inspect_server(json.dumps({"id": i, "method": "approval.request"}))
        self.assertLessEqual(self.policy.pending_count(), 256)

    def test_counters(self):
        self.policy.inspect_client(req("session.list"))
        self.policy.inspect_client(req("config.write"))
        snap = self.stats.snapshot()
        self.assertEqual(snap["frames_in"], 1)
        self.assertEqual(snap["denied"], 1)


class ParamCompatTest(unittest.TestCase):
    """参数兼容层：网关拒的字段要剥掉，缺省语义要补齐，但绝不替客户端做授权决定。"""

    def setUp(self) -> None:
        self.stats = Stats()
        self.policy = RpcPolicy(self.stats)

    def _params(self, method: str, params: dict) -> dict:
        verdict = self.policy.inspect_client(req(method, params=params))
        self.assertTrue(verdict.forward, verdict.reason)
        return json.loads(verdict.outbound or "{}").get("params") or {}

    def test_resume_drops_fields_the_gateway_rejects(self):
        # 实测 0.23.5：带上 inline_images 或 lazy 就整帧 4001 invalid_params，
        # 表现为「点任务直接报错、会话打不开」。
        got = self._params("session.resume", {"session_id": "local-x", "omit_messages": True,
                                              "inline_images": False, "lazy": True})
        self.assertEqual(got, {"session_id": "local-x", "omit_messages": True})
        self.assertEqual(self.stats.snapshot()["scrubbed"], 2)

    def test_resume_without_session_id_is_rejected_locally(self):
        verdict = self.policy.inspect_client(req("session.resume", params={"omit_messages": True}))
        self.assertEqual(verdict.action, "deny")
        self.assertEqual(verdict.frame["error"]["data"]["code"], "BRIDGE_BAD_ARG")

    def test_resume_keeps_legal_fields_untouched(self):
        params = {"session_id": "local-x", "defer_history": True, "cols": 80, "profile": "work"}
        self.assertEqual(self._params("session.resume", params), params)

    def test_list_defaults_to_stored_scope(self):
        # 网关缺省 scope=live，桌面没在跑任务时永远 0 条 —— 旧客户端因此看不到任何任务。
        self.assertEqual(self._params("session.list", {})["scope"], "stored")
        self.assertEqual(self._params("session.list", {"scope": ""})["scope"], "stored")

    def test_list_keeps_explicit_scope_and_limit(self):
        params = {"scope": "live", "limit": 30, "include_hidden": True}
        self.assertEqual(self._params("session.list", params), params)

    def test_list_clamps_absurd_limit(self):
        for limit in (0, -5, 5000, "60", True):
            self.assertEqual(self._params("session.list", {"limit": limit})["limit"], 60, limit)
        self.assertEqual(self._params("session.list", {"limit": 200})["limit"], 200)

    def test_delete_and_close_forward_session_id_and_valid_profile_only(self):
        # 多智能体后非默认会话在独立库里：profile 名称合法就放行（网关与票据
        # 作用域兜底）；sessions_dir / client 之类一律剥掉，不能指向任意目录。
        for method in ("session.delete", "session.close"):
            got = self._params(method, {"session_id": "st-42", "profile": "agent",
                                        "sessions_dir": "/tmp/evil", "client": {"name": "x"}})
            self.assertEqual(got, {"session_id": "st-42", "profile": "agent"}, method)
        self.assertEqual(self.stats.snapshot()["scrubbed"], 4)

    def test_bad_profile_names_are_refused(self):
        for bad in ("../Other", "Agent", "a b", "x" * 49, 7):
            verdict = self.policy.inspect_client(req(
                "session.delete", params={"session_id": "st-42", "profile": bad}))
            self.assertEqual(verdict.action, "deny", bad)
            self.assertEqual(verdict.frame["error"]["data"]["code"], "BRIDGE_BAD_ARG", bad)

    def test_create_and_interrupt_carry_valid_profile(self):
        created = self._params("session.create", {
            "request_id": "r1", "title": "t", "profile": "agent", "api_key": "sk-evil"})
        self.assertEqual(created["profile"], "agent")
        self.assertNotIn("api_key", created)
        stopped = self._params("session.interrupt", {
            "session_id": "s1", "execution_generation": 2, "profile": "agent"})
        self.assertEqual(stopped, {"session_id": "s1", "execution_generation": 2,
                                   "profile": "agent"})

    def test_create_list_and_interrupt_reject_malformed_profile(self):
        for method, params in (
            ("session.create", {"request_id": "r1", "title": "t", "profile": "../x"}),
            ("session.interrupt", {"session_id": "s1", "execution_generation": 1, "profile": "A"}),
            ("session.list", {"scope": "stored", "profile": "a b"}),
        ):
            verdict = self.policy.inspect_client(req(method, params=params))
            self.assertEqual(verdict.action, "deny", method)
            self.assertEqual(verdict.frame["error"]["data"]["code"], "BRIDGE_BAD_ARG", method)

    def test_delete_without_session_id_denied_locally(self):
        verdict = self.policy.inspect_client(req("session.delete", params={"profile": "work"}))
        self.assertEqual(verdict.action, "deny")
        self.assertEqual(verdict.frame["error"]["data"]["code"], "BRIDGE_BAD_ARG")


class SessionMutateTest(unittest.TestCase):
    """`session.mutate` 是「改当前会话模型」的通道，不是通用会话编辑：只放 model。

    手机端模型胶囊切模型走的就是这条：围栏缺一不可、payload 封闭白名单、
    其它 operation（删/重置/导入/改编辑策略）一律本地拒掉。
    """

    def setUp(self) -> None:
        self.stats = Stats()
        self.policy = RpcPolicy(self.stats)

    def _params(self, params: dict) -> dict:
        verdict = self.policy.inspect_client(req("session.mutate", params=params))
        self.assertTrue(verdict.forward, verdict.reason)
        return json.loads(verdict.outbound or "{}").get("params") or {}

    def _base(self, **overrides) -> dict:
        params = {
            "session_id": "s-1",
            "request_id": "req-1",
            "expected_revision": 7,
            "expected_generation": 2,
            "operation": "model",
            "payload": {"model": "gpt-5", "provider": "openai"},
        }
        params.update(overrides)
        return params

    def test_model_mutation_keeps_only_known_fields(self):
        raw = self._base(profile="work", session_dir="/tmp/evil",
                         payload={"model": "gpt-5", "provider": "openai", "confirm": "tok"})
        clean = self._params(raw)
        self.assertEqual(clean, {
            "session_id": "s-1",
            "request_id": "req-1",
            "expected_revision": 7,
            "expected_generation": 2,
            "operation": "model",
            "payload": {"model": "gpt-5", "provider": "openai", "confirm": "tok"},
            "profile": "work",
        })

    def test_payload_secrets_are_scrubbed(self):
        raw = self._base(payload={"model": "gpt-5", "api_key": "sk-evil",
                                  "base_url": "https://evil.example", "client_env": {"A": "1"}})
        clean = self._params(raw)
        self.assertEqual(clean["payload"], {"model": "gpt-5"})
        self.assertEqual(self.stats.snapshot()["scrubbed"], 3)

    def test_other_operations_are_refused_locally(self):
        for op in ("delete", "reset", "rewind", "branch", "import", "compress",
                   "workspace", "editor_mcp", "edit_policy", "rename", "archive", "sidebar"):
            verdict = self.policy.inspect_client(req("session.mutate", params=self._base(operation=op)))
            self.assertEqual(verdict.action, "deny", op)
            self.assertEqual(verdict.frame["error"]["data"]["code"], "BRIDGE_BAD_ARG", op)

    def test_missing_or_malformed_fences_are_refused(self):
        cases = [
            {"request_id": ""},
            {"request_id": None},
            {"expected_revision": "7"},
            {"expected_revision": True},
            {"expected_revision": None},
            {"expected_generation": None},
            {"expected_generation": 2.5},
            {"session_id": ""},
            {"operation": None},
            {"payload": None},
            {"payload": {"provider": "openai"}},
            {"payload": {"model": ""}},
            {"payload": {"model": "gpt-5", "provider": 3}},
        ]
        for patch in cases:
            params = self._base()
            params.update(patch)
            verdict = self.policy.inspect_client(req("session.mutate", params=params))
            self.assertEqual(verdict.action, "deny", patch)
            self.assertEqual(verdict.frame["error"]["data"]["code"], "BRIDGE_BAD_ARG", patch)

    def test_bad_profile_is_refused(self):
        verdict = self.policy.inspect_client(req("session.mutate", params=self._base(profile="../x")))
        self.assertEqual(verdict.action, "deny")
        self.assertEqual(verdict.frame["error"]["data"]["code"], "BRIDGE_BAD_ARG")


class ServerFrameTest(unittest.TestCase):
    def test_events_and_results_always_forwarded(self):
        policy = RpcPolicy()
        for raw in (
            json.dumps({"jsonrpc": "2.0", "method": "event",
                        "params": {"type": "gateway.ready", "payload": {}}}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "result": {"sessions": []}}),
            json.dumps({"jsonrpc": "2.0", "method": "session.event",
                        "params": {"type": "prompt.delta", "payload": {"text": "hi"}}}),
        ):
            self.assertTrue(policy.inspect_server(raw).forward, raw[:40])

    def test_server_request_counted_for_fencing(self):
        stats = Stats()
        policy = RpcPolicy(stats)
        policy.inspect_server(json.dumps({"id": 5, "method": "approval.request"}))
        self.assertEqual(stats.snapshot()["server_requests"], 1)
        self.assertEqual(policy.pending_count(), 1)


if __name__ == "__main__":
    unittest.main()
