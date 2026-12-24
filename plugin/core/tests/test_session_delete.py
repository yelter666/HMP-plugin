"""session.delete 桥代发 REST 的契约测试（不需要真实网关）。

钉住六件事：
1. URL = api_origin + /api/sessions/{id}，id 做 URL 编码；
2. 先 GET 详情拿 runtime_revision + runtime_generation，再 DELETE 带
   request_id + expected_revision + expected_generation（generation 对 delete 必填，
   缺了上游判 invalid_params——2026-12-10 真机复现后钉住）；
3. 票据一次性：GET 与 DELETE 各取一张，header 是 x-hermes-gateway-ticket；
4. 成功/幂等 404/拒绝 的结果映射；
5. 本地拦截产出的 JSON-RPC error 帧结构。
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hermes_companion import session_delete as sd  # noqa: E402


class DeleteUrlTests(unittest.TestCase):
    def test_url_encodes_session_id(self):
        self.assertEqual(
            sd.delete_url("http://127.0.0.1:9119/", "local-c7c3/x"),
            "http://127.0.0.1:9119/api/sessions/local-c7c3%2Fx",
        )


class DeleteCallTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.minted = []
        self.tickets = iter(["tk-get", "tk-delete"])

    def http(self, responses):
        """responses: list of (status, payload) 按调用顺序返回。"""
        it = iter(responses)

        def call(method, url, headers, body):
            self.calls.append((method, url, headers, body))
            return next(it)
        return call

    def mint(self, profile=None):
        self.minted.append(profile)
        return next(self.tickets)

    def test_success_gets_revision_then_deletes_with_identity(self):
        result = sd.delete_session(
            "http://h", self.mint, "local-abc",
            http=self.http([(200, {"runtime_revision": 7, "runtime_generation": 3}),
                            (200, {"ok": True, "deleted_ids": ["local-abc"]})]),
            request_id="rid-fixed")
        self.assertEqual(result["deleted"], "local-abc")
        self.assertEqual(result["deleted_ids"], ["local-abc"])
        # 两次调用：GET 拿 revision + DELETE
        self.assertEqual([c[0] for c in self.calls], ["GET", "DELETE"])
        self.assertEqual(self.calls[0][2][sd.HEADER], "tk-get")
        self.assertEqual(self.calls[1][2][sd.HEADER], "tk-delete")
        # identity 走 query 参数（FastAPI 从 query 取，不是 body）
        import urllib.parse
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.calls[1][1]).query)
        self.assertEqual(query["expected_revision"], ["7"])
        self.assertEqual(query["expected_generation"], ["3"],
                         "delete 的 expected_generation 必填，缺了上游 400 invalid_params")
        self.assertEqual(query["request_id"], ["rid-fixed"])
        self.assertIsNone(self.calls[1][3], "DELETE 无 body")

    def test_missing_revision_falls_back_to_zero(self):
        sd.delete_session("http://h", self.mint, "x",
                          http=self.http([(200, {}), (200, {})]),
                          request_id="rid")
        import urllib.parse
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.calls[1][1]).query)
        self.assertEqual(query["expected_revision"], ["0"])
        self.assertEqual(query["expected_generation"], ["0"])

    def test_404_is_idempotent_success(self):
        result = sd.delete_session(
            "http://h", self.mint, "gone",
            http=self.http([(404, {}), (404, {"detail": "not_found"})]))
        self.assertTrue(result["already_absent"])
        self.assertEqual(result["deleted"], "gone")

    def test_refused_raises_typed_error(self):
        with self.assertRaises(sd.SessionDeleteError) as ctx:
            sd.delete_session(
                "http://h", self.mint, "x",
                http=self.http([(200, {"runtime_revision": 1}),
                                (403, {"detail": "profile_mismatch"})]))
        self.assertEqual(ctx.exception.code, "DELETE_REFUSED")
        self.assertIn("profile_mismatch", ctx.exception.message)

    def test_missing_origin_or_id_rejected(self):
        with self.assertRaises(sd.SessionDeleteError):
            sd.delete_session("", self.mint, "x", http=self.http([]))
        with self.assertRaises(sd.SessionDeleteError):
            sd.delete_session("http://h", self.mint, "", http=self.http([]))
        self.assertEqual(self.calls, [], "参数不合法时不应发出任何 HTTP")


class ProfileScopeTests(unittest.TestCase):
    def test_profile_added_to_both_detail_and_delete_with_scoped_tickets(self):
        calls, minted = [], []

        def http(method, url, headers, body):
            calls.append((method, url, headers))
            if method == "GET":
                return 200, {"runtime_revision": 4, "runtime_generation": 2, "profile_name": "agent"}
            return 200, {"ok": True, "deleted_ids": ["local-a"]}

        tickets = iter(["tk-get", "tk-delete"])

        def mint(profile=None):
            minted.append(profile)
            return next(tickets)

        sd.delete_session("http://h", mint, "local-a", http=http, request_id="rid", profile="agent")
        import urllib.parse
        for method, url, headers in calls:
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            self.assertEqual(query.get("profile"), ["agent"], method)
        self.assertEqual([c[0] for c in calls], ["GET", "DELETE"])
        self.assertEqual(minted, ["agent", "agent"], "详情与删除两张票都按同一 profile 取")
        self.assertEqual(calls[0][2][sd.HEADER], "tk-get")
        self.assertEqual(calls[1][2][sd.HEADER], "tk-delete")

    def test_default_profile_omits_query_and_uses_default_ticket(self):
        self.assertEqual(sd.delete_url("http://h", "s1"), "http://h/api/sessions/s1")
        self.assertEqual(sd.delete_url("http://h", "s1", profile=None),
                         "http://h/api/sessions/s1")
        self.assertIn("?profile=agent", sd.delete_url("http://h", "s1", profile="agent"))


class ErrorFrameTests(unittest.TestCase):
    def test_error_frame_keeps_id_and_code(self):
        frame = sd.error_frame("rpc-7", "DELETE_REFUSED", "主机拒绝了删除")
        self.assertEqual(frame["jsonrpc"], "2.0")
        self.assertEqual(frame["id"], "rpc-7")
        self.assertEqual(frame["error"]["code"], -32601)
        self.assertEqual(frame["error"]["data"]["code"], "DELETE_REFUSED")
        self.assertEqual(frame["error"]["data"]["method"], "session.delete")


if __name__ == "__main__":
    unittest.main()
