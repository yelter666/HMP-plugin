"""desktop.* 桥代发 REST 的契约测试（不需要真实网关）。

钉住：
1. 每个 HTTP 请求各取一张票，header 是 x-hermes-gateway-ticket；
2. profile 由桥从 /api/profiles/active 解析，cron 系接口显式带 profile；
3. 写操作的方法 / URL / body 白名单；
4. 资源库候选路径提取规则与 iOS ArtifactCandidates 对齐；
5. JSON-RPC 错误帧结构与未知方法拒绝。
"""
import json
import sys
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hermes_companion import desktop_api as da  # noqa: E402


class FakeGateway:
    """假网关。

    - `responses`：按请求到达顺序弹出（串行路径的用例继续用它，最直观）；
    - `routes`：按 URL 路径精确匹配应答（`/api/...` 或 `(method, path)`），供并发发出
      多个 GET 的用例使用——并发下到达顺序不定，按顺序弹会把应答配错。
    - `mint` 用独立计数发号，线程安全；`calls`/`tickets` 的追加同样加锁。
    """

    def __init__(self, responses=None, routes=None):
        self.responses = list(responses or [])
        self.routes = dict(routes or {})
        self.calls = []
        self.tickets = []
        self._lock = threading.Lock()
        self._minted = 0

    def http(self, method, url, headers, body):
        ticket = headers.get(da.HEADER)
        path = urllib.parse.urlsplit(url).path
        with self._lock:
            self.calls.append((method, url, headers, body))
            self.tickets.append(ticket)
            entry = self.routes.get((method, path), self.routes.get(path))
            if entry is None and self.responses:
                entry = self.responses.pop(0)
        if entry is None:
            raise AssertionError(f"unexpected request: {method} {url}")
        if callable(entry):
            return entry(method, url, headers, body)
        return entry

    def _next_ticket(self) -> str:
        with self._lock:
            self._minted += 1
            return f"tk-{self._minted}"

    def mint(self, purpose="native-http", *, profile=None):
        return self._next_ticket()


def q(url):
    return urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)


class ProfileDispatchTests(unittest.TestCase):
    def test_profiles_bundles_listing_active_and_soul(self):
        # 列表与 active 并发发出，应答按 URL 路由（到达顺序不定）。
        gw = FakeGateway(routes={
            "/api/profiles": (200, {
                "profiles": [{"name": "default", "is_default": True, "model": "m",
                              "skill_count": 3}]}),
            "/api/profiles/active": (200, {"active": "default", "current": "default"}),
            "/api/profiles/default/soul": (200, {"content": "hello soul", "exists": True}),
        })
        result = da.dispatch("http://h", gw.mint, da.METHOD_PROFILES, {}, http=gw.http)
        self.assertEqual(result["active"], "default")
        self.assertEqual(result["soul"]["content"], "hello soul")
        self.assertEqual(result["profiles"][0]["name"], "default")
        self.assertEqual([c[0] for c in gw.calls], ["GET", "GET", "GET"])
        paths = sorted(urllib.parse.urlsplit(c[1]).path for c in gw.calls)
        self.assertEqual(paths, ["/api/profiles", "/api/profiles/active",
                                 "/api/profiles/default/soul"])
        # 三次请求三张票，且互不复用
        self.assertEqual(len(gw.tickets), 3)
        self.assertEqual(sorted(gw.tickets), ["tk-1", "tk-2", "tk-3"])

    def test_profile_sessions_reads_rest_for_named_profile(self):
        gw = FakeGateway([
            (200, {"sessions": [
                {"id": "local-a", "title": "新对话", "source": "gui", "message_count": 2,
                 "last_activity_at": 1700000000.0, "profile_name": "agent", "hidden": 0,
                 "archived": False, "secret_transcript": "must not leak"},
                {"id": "local-b", "title": "Bot Chat", "hidden": 1, "archived": False},
                {"id": "local-c", "title": "归档的", "hidden": 0, "archived": True},
            ]}),
        ])
        result = da.dispatch("http://h", gw.mint, da.METHOD_SESSIONS,
                             {"name": "agent", "limit": 60}, http=gw.http)
        self.assertEqual(result["profile"], "agent")
        self.assertEqual([row["id"] for row in result["sessions"]], ["local-a"])
        row = result["sessions"][0]
        self.assertEqual(row["profile_name"], "agent")
        self.assertNotIn("secret_transcript", row, "REST 行只裁剪转发列表要用的字段")
        query = q(gw.calls[0][1])
        self.assertEqual(query["profile"], ["agent"])
        self.assertEqual(query["order"], ["recent"])
        self.assertEqual(query["limit"], ["60"])
        self.assertTrue(gw.calls[0][1].startswith("http://h/api/sessions?"))

    def test_profile_sessions_accepts_scoped_ticket_and_defaults_profile_name(self):
        gw = FakeGateway([(200, {"sessions": [{"id": "local-x", "title": "", "hidden": 0}]})])
        seen = []

        def mint_scoped(scope, purpose):
            seen.append((scope, purpose))
            return f"tk-{scope}"

        result = da.dispatch("http://h", gw.mint, da.METHOD_SESSIONS,
                             {"name": "work", "limit": 999}, http=gw.http,
                             mint_scoped=mint_scoped)
        self.assertEqual(seen, [("work", "native-http")], "按目标 profile 取票")
        self.assertEqual(gw.tickets, ["tk-work"])
        self.assertEqual(result["sessions"][0]["profile_name"], "work")
        self.assertEqual(q(gw.calls[0][1])["limit"], ["200"], "limit 有上限")
        with self.assertRaises(da.DesktopApiError):
            da.dispatch("http://h", gw.mint, da.METHOD_SESSIONS, {"name": "../x"},
                        http=gw.http)

    def test_unknown_desktop_method_rejected(self):
        with self.assertRaises(da.DesktopApiError) as ctx:
            da.dispatch("http://h", lambda: "tk", "desktop.nope", {}, http=FakeGateway([]).http)
        self.assertEqual(ctx.exception.code, "UNKNOWN_METHOD")
        self.assertFalse(da.is_desktop_method("desktop.nope"))

    def test_empty_origin_fails_fast(self):
        with self.assertRaises(da.DesktopApiError) as ctx:
            da.dispatch("", lambda: "tk", da.METHOD_PROFILES, {}, http=FakeGateway([]).http)
        self.assertEqual(ctx.exception.code, "GATEWAY_UNAVAILABLE")


class MarketTests(unittest.TestCase):
    def test_market_trims_rows_and_passes_profile(self):
        # 五块数据并发取，按 URL 路由应答。
        gw = FakeGateway(routes={
            "/api/profiles/active": (200, {"active": "default"}),
            "/api/dashboard/plugins": (200, [{"name": "p1", "label": "P1", "secret": "x"}]),
            "/api/dashboard/plugins/hub": (200, {
                "plugins": [{"name": "hub1", "runtime_status": "enabled", "path": "/big"}]}),
            "/api/skills": (200, [{"name": "s1", "enabled": True, "provenance": "bundled",
                                   "extra": 1}]),
            "/api/skills/hub/official": (200, {
                "skills": [{"name": "o1", "identifier": "official/x/o1", "installed": False}]}),
            "/api/mcp/servers": (200, {
                "servers": [{"name": "m1", "enabled": True, "env": {"K": "***"}}]}),
        })
        result = da.dispatch("http://h", gw.mint, da.METHOD_MARKET, {}, http=gw.http)
        self.assertEqual(result["profile"], "default")
        self.assertEqual(result["plugins"], [{"name": "p1", "label": "P1"}])
        self.assertEqual(result["plugin_hub"], [{"name": "hub1", "runtime_status": "enabled"}])
        self.assertEqual(result["skills"], [{"name": "s1", "enabled": True, "provenance": "bundled"}])
        self.assertEqual(result["skill_hub"][0]["identifier"], "official/x/o1")
        self.assertEqual(result["mcp_servers"], [{"name": "m1", "enabled": True}])
        # 5 个数据接口都显式带 profile
        data_calls = [c for c in gw.calls if not c[1].endswith("/api/profiles/active")]
        self.assertEqual(len(data_calls), 5)
        for call in data_calls:
            self.assertEqual(q(call[1]).get("profile"), ["default"], call[1])
        self.assertEqual(len(gw.tickets), 6)
        self.assertEqual(len(set(gw.tickets)), 6, "票据一次性，不得复用")

    def test_toggle_sends_put_with_body_and_profile(self):
        gw = FakeGateway([
            (200, {"active": "default"}),
            (200, {"ok": True}),
        ])
        result = da.dispatch("http://h", gw.mint, da.METHOD_MARKET_TOGGLE,
                             {"name": "apple-notes", "enabled": False}, http=gw.http)
        self.assertTrue(result["ok"])
        self.assertFalse(result["enabled"])
        method, url, headers, body = gw.calls[1]
        self.assertEqual(method, "PUT")
        self.assertTrue(url.startswith("http://h/api/skills/toggle?"))
        self.assertEqual(json.loads(body), {"name": "apple-notes", "enabled": False})
        self.assertEqual(headers["Content-Type"], "application/json")

    def test_install_and_uninstall(self):
        gw = FakeGateway([
            (200, {"active": "default"}),
            (200, {"ok": True}),
        ])
        da.dispatch("http://h", gw.mint, da.METHOD_MARKET_INSTALL,
                    {"identifier": "official/research/foo"}, http=gw.http)
        self.assertEqual(gw.calls[1][0], "POST")
        self.assertIn("/api/skills/hub/install", gw.calls[1][1])
        self.assertEqual(json.loads(gw.calls[1][3]), {"identifier": "official/research/foo"})

        gw2 = FakeGateway([
            (200, {"active": "default"}),
            (200, {"ok": True}),
        ])
        da.dispatch("http://h", gw2.mint, da.METHOD_MARKET_UNINSTALL,
                    {"name": "foo"}, http=gw2.http)
        self.assertIn("/api/skills/hub/uninstall", gw2.calls[1][1])
        self.assertEqual(json.loads(gw2.calls[1][3]), {"name": "foo"})

    def test_bad_args_rejected_before_http(self):
        gw = FakeGateway([])
        with self.assertRaises(da.DesktopApiError) as ctx:
            da.dispatch("http://h", gw.mint, da.METHOD_MARKET_TOGGLE,
                        {"name": "a/b", "enabled": True}, http=gw.http)
        self.assertEqual(ctx.exception.code, "BAD_ARG")
        with self.assertRaises(da.DesktopApiError):
            da.dispatch("http://h", gw.mint, da.METHOD_MARKET_TOGGLE,
                        {"name": "ok", "enabled": "yes"}, http=gw.http)
        self.assertEqual(gw.calls, [])

    def test_search_requires_query(self):
        gw = FakeGateway([
            (200, {"active": "default"}),
            (200, {"results": [{"name": "r1", "identifier": "official/a/r1"}],
                   "source_counts": {"official": 1}, "timed_out": False}),
        ])
        result = da.dispatch("http://h", gw.mint, da.METHOD_MARKET_SEARCH,
                             {"q": "git"}, http=gw.http)
        self.assertEqual(result["results"], [{"name": "r1", "identifier": "official/a/r1"}])
        self.assertEqual(q(gw.calls[1][1])["q"], ["git"])
        with self.assertRaises(da.DesktopApiError):
            da.dispatch("http://h", gw.mint, da.METHOD_MARKET_SEARCH, {"q": " "},
                        http=FakeGateway([]).http)

    def test_upstream_error_maps_to_typed_error(self):
        denied = (403, {"detail": "profile_scope_mismatch"})
        gw = FakeGateway(routes={
            "/api/profiles/active": (200, {"active": "default"}),
            "/api/dashboard/plugins": denied,
            "/api/dashboard/plugins/hub": denied,
            "/api/skills": denied,
            "/api/skills/hub/official": denied,
            "/api/mcp/servers": denied,
        })
        with self.assertRaises(da.DesktopApiError) as ctx:
            da.dispatch("http://h", gw.mint, da.METHOD_MARKET, {}, http=gw.http)
        self.assertEqual(ctx.exception.code, "UPSTREAM_REFUSED")
        self.assertIn("profile_scope_mismatch", ctx.exception.message)


class RoutineTests(unittest.TestCase):
    def test_routines_bundles_three_lists_with_profile(self):
        # 三块列表并发取，按 URL 路由应答。
        gw = FakeGateway(routes={
            "/api/profiles/active": (200, {"active": "default"}),
            "/api/cron/jobs": (200, {
                "jobs": [{"id": "j1", "name": "N", "schedule": {"expr": "* * * * *"},
                          "hermes_home": "/huge"}]}),
            "/api/cron/blueprints": (200, {
                "blueprints": [{"key": "morning-brief", "title": "Morning",
                                "fields": [], "prefill": {"prompt": "x"}}]}),
            "/api/cron/delivery-targets": (200, {
                "targets": [{"id": "local", "name": "Local", "home_target_set": True}]}),
        })
        result = da.dispatch("http://h", gw.mint, da.METHOD_ROUTINES, {}, http=gw.http)
        self.assertEqual(result["jobs"][0]["id"], "j1")
        self.assertNotIn("hermes_home", result["jobs"][0])
        self.assertEqual(result["blueprints"][0]["key"], "morning-brief")
        self.assertEqual(result["targets"], [{"id": "local", "name": "Local"}])
        data_calls = [c for c in gw.calls if not c[1].endswith("/api/profiles/active")]
        self.assertEqual(len(data_calls), 3)
        for call in data_calls:
            self.assertEqual(q(call[1]).get("profile"), ["default"])

    def test_action_paths_and_delete(self):
        for action, method, suffix in [
            ("pause", "POST", "/pause"),
            ("resume", "POST", "/resume"),
            ("trigger", "POST", "/trigger"),
            ("cancel", "POST", "/cancel"),
            ("delete", "DELETE", ""),
        ]:
            gw = FakeGateway([(200, {"active": "default"}), (200, {"ok": True})])
            result = da.dispatch("http://h", gw.mint, da.METHOD_ROUTINE_ACTION,
                                 {"job_id": "abc123", "action": action}, http=gw.http)
            self.assertTrue(result["ok"])
            call = gw.calls[1]
            self.assertEqual(call[0], method, action)
            self.assertTrue(call[1].startswith(f"http://h/api/cron/jobs/abc123{suffix}?"))
            self.assertEqual(q(call[1])["profile"], ["default"])
            self.assertIsNone(call[3])
        gw = FakeGateway([])
        with self.assertRaises(da.DesktopApiError) as ctx:
            da.dispatch("http://h", gw.mint, da.METHOD_ROUTINE_ACTION,
                        {"job_id": "abc", "action": "explode"}, http=gw.http)
        self.assertEqual(ctx.exception.code, "BAD_ARG")

    def test_runs_uses_limit_and_quotes_id(self):
        gw = FakeGateway([
            (200, {"active": "default"}),
            (200, {"runs": [{"id": "r1", "status": "ok", "messages": [1, 2]}], "limit": 5}),
        ])
        result = da.dispatch("http://h", gw.mint, da.METHOD_ROUTINE_RUNS,
                             {"job_id": "abc", "limit": 5}, http=gw.http)
        self.assertEqual(result["runs"], [{"id": "r1", "status": "ok"}])
        self.assertEqual(q(gw.calls[1][1])["limit"], ["5"])

    def test_create_direct_job_whitelists_fields(self):
        gw = FakeGateway([
            (200, {"active": "default"}),
            (200, {"id": "new1", "name": "Brief", "schedule": {"expr": "0 9 * * *"}}),
        ])
        result = da.dispatch("http://h", gw.mint, da.METHOD_ROUTINE_CREATE,
                             {"name": "Brief", "prompt": "say hi",
                              "schedule": "0 9 * * *", "deliver": "local",
                              "profile": "other", "shell": "rm -rf"}, http=gw.http)
        self.assertTrue(result["ok"])
        body = json.loads(gw.calls[1][3])
        self.assertEqual(body["schedule"], "0 9 * * *")
        self.assertEqual(body["name"], "Brief")
        self.assertNotIn("profile", body, "profile 只走 query，不接受调用方塞进 body")
        self.assertNotIn("shell", body)
        with self.assertRaises(da.DesktopApiError):
            da.dispatch("http://h", gw.mint, da.METHOD_ROUTINE_CREATE,
                        {"name": "x"}, http=FakeGateway([]).http)

    def test_create_from_blueprint(self):
        gw = FakeGateway([
            (200, {"active": "default"}),
            (200, {"id": "b1", "name": "Morning briefing"}),
        ])
        result = da.dispatch("http://h", gw.mint, da.METHOD_ROUTINE_CREATE,
                             {"blueprint": "morning-brief", "values": {"time": "08:00"}},
                             http=gw.http)
        self.assertEqual(result["job"]["id"], "b1")
        self.assertIn("/api/cron/blueprints/instantiate", gw.calls[1][1])
        self.assertEqual(json.loads(gw.calls[1][3]),
                         {"blueprint": "morning-brief", "values": {"time": "08:00"}})

    def test_jobs_carry_live_state_and_edit_fields(self):
        gw = FakeGateway(routes={
            "/api/profiles/active": (200, {"active": "default"}),
            "/api/cron/jobs": (200, {"jobs": [
                {"id": "j1", "name": "N", "catch_up": True, "context_from": ["self"],
                 "no_agent": True, "script": "scripts/x.sh",
                 "latest_execution": {"status": "claimed", "error": "secret"}},
                {"id": "j2", "name": "M", "latest_execution": {"status": "failed"}},
                {"id": "j3", "name": "P", "live_execution": {"id": "e1"}},
            ]}),
            "/api/cron/blueprints": (200, {"blueprints": []}),
            "/api/cron/delivery-targets": (200, {"targets": []}),
        })
        result = da.dispatch("http://h", gw.mint, da.METHOD_ROUTINES, {}, http=gw.http)
        self.assertTrue(result["jobs"][0]["live"])
        self.assertFalse(result["jobs"][1]["live"])
        self.assertTrue(result["jobs"][2]["live"])
        self.assertEqual(result["jobs"][0]["catch_up"], True)
        self.assertEqual(result["jobs"][0]["context_from"], ["self"])
        self.assertTrue(result["jobs"][0]["no_agent"])
        self.assertEqual(result["jobs"][0]["script"], "scripts/x.sh")
        self.assertNotIn("latest_execution", result["jobs"][0])
        self.assertNotIn("live_execution", result["jobs"][2])

    def test_update_whitelists_fields_and_puts(self):
        gw = FakeGateway([
            (200, {"active": "default"}),
            (200, {"id": "abc", "name": "N2", "schedule": {"expr": "0 9 * * *"},
                   "latest_execution": {"status": "running"}}),
        ])
        result = da.dispatch("http://h", gw.mint, da.METHOD_ROUTINE_UPDATE, {
            "job_id": "abc",
            "updates": {"name": "N2", "prompt": "do it", "schedule": "0 9 * * *",
                        "deliver": "origin", "catch_up": True, "repeat": 3,
                        "context_from": ["self"], "model": "", "provider": None},
            "profile": "other", "shell": "rm -rf",
        }, http=gw.http)
        self.assertTrue(result["ok"])
        self.assertEqual(result["updated"], sorted([
            "name", "prompt", "schedule", "deliver", "catch_up", "repeat",
            "context_from", "model", "provider",
        ]))
        self.assertTrue(result["job"]["live"])
        call = gw.calls[1]
        self.assertEqual(call[0], "PUT")
        self.assertTrue(call[1].startswith("http://h/api/cron/jobs/abc?"))
        self.assertEqual(q(call[1])["profile"], ["default"])
        body = json.loads(call[3])
        self.assertEqual(set(body["updates"]), {
            "name", "prompt", "schedule", "deliver", "catch_up", "repeat",
            "context_from", "model", "provider",
        })
        self.assertEqual(body["updates"]["catch_up"], True)
        self.assertIs(body["updates"]["repeat"], 3)
        self.assertEqual(body["updates"]["context_from"], ["self"])
        self.assertIsNone(body["updates"]["model"])
        self.assertIsNone(body["updates"]["provider"])
        self.assertNotIn("profile", body, "profile 只走 query，不接受调用方塞进 body")
        self.assertNotIn("shell", body)

    def test_update_clears_tristate_and_rejects_bad_updates(self):
        gw = FakeGateway([
            (200, {"active": "default"}),
            (200, {"id": "abc", "name": "N", "schedule": {"expr": "0 9 * * *"}}),
        ])
        result = da.dispatch("http://h", gw.mint, da.METHOD_ROUTINE_UPDATE,
                             {"job_id": "abc",
                              "updates": {"catch_up": None, "repeat": None,
                                          "context_from": [], "deliver": ""}},
                             http=gw.http)
        self.assertTrue(result["ok"])
        updates = json.loads(gw.calls[1][3])["updates"]
        self.assertIsNone(updates["catch_up"])
        self.assertIsNone(updates["repeat"])
        self.assertEqual(updates["context_from"], [])
        self.assertEqual(updates["deliver"], "local")

        for bad in [
            {"job_id": "abc", "updates": {}},
            {"job_id": "abc", "updates": {"shell": "x"}},
            {"job_id": "abc", "updates": {"prompt": "  "}},
            {"job_id": "abc", "updates": {"catch_up": "yes"}},
            {"job_id": "abc", "updates": {"repeat": 0}},
            {"job_id": "abc", "updates": {"repeat": True}},
            {"job_id": "abc", "updates": {"context_from": [1]}},
            {"job_id": "abc", "updates": {"context_from": ["x"] * 11}},
        ]:
            empty = FakeGateway([])
            with self.assertRaises(da.DesktopApiError) as ctx:
                da.dispatch("http://h", empty.mint, da.METHOD_ROUTINE_UPDATE, bad,
                            http=empty.http)
            self.assertEqual(ctx.exception.code, "BAD_ARG", bad)
            self.assertEqual(empty.calls, [], bad)


class CandidateExtractionTests(unittest.TestCase):
    def test_media_markers_and_tool_call_args(self):
        messages = [
            {"role": "user", "content": "写一份报告"},
            {"role": "assistant", "content": "见 MEDIA:/Users/me/out/report.pdf。",
             "tool_calls": [{"function": {
                 "name": "write_file",
                 "arguments": json.dumps({"path": "/Users/me/out/chart.png", "text": "x"})}}]},
            {"role": "tool", "tool_name": "write_file", "content": "wrote /Users/me/out/notes.md ok"},
        ]
        found = da.extract_candidates(messages)
        self.assertIn("/Users/me/out/report.pdf", found)
        self.assertIn("/Users/me/out/chart.png", found)
        self.assertIn("/Users/me/out/notes.md", found)
        self.assertNotIn("/Users/me/out", found)

    def test_filters_non_whitelisted_and_urls(self):
        messages = [{"role": "assistant",
                     "content": "MEDIA:/Users/me/a.zip https://example.com/x.pdf",
                     "tool_calls": [{"function": {
                         "name": "write_file",
                         "arguments": "{\"path\": \"~/out/final.md\"}"}}]}]
        found = da.extract_candidates(messages)
        self.assertEqual(found, ["~/out/final.md"])

    def test_library_aggregates_and_dedupes(self):
        # 会话消息改为并发取，按 URL 路由应答。
        gw = FakeGateway(routes={
            "/api/profiles/active": (200, {"active": "default"}),
            "/api/sessions": (200, {"sessions": [
                {"id": "s1", "title": "报告", "last_active": 200.0, "message_count": 3,
                 "archived": 0, "hidden": 0},
                {"id": "s2", "title": "旧的", "last_active": 100.0, "message_count": 1,
                 "archived": 0, "hidden": 0},
                {"id": "s3", "title": "归档", "archived": 1},
            ]}),
            "/api/sessions/s1/messages": (200, {"messages": [
                {"role": "assistant", "content": "MEDIA:/Users/me/r.md"},
                {"role": "assistant", "content": "",
                 "tool_calls": [{"function": {"name": "write_file",
                                 "arguments": "{\"path\": \"/Users/me/b.png\"}"}}]},
            ]}),
            "/api/sessions/s2/messages": (200, {
                "messages": [{"role": "assistant", "content": "MEDIA:/Users/me/r.md"}]}),
        })
        entries = [
            {"path": "/Users/me/r.md", "name": "r.md", "ext": "md", "size": 10, "mtime": 150.0},
            {"path": "/Users/me/b.png", "name": "b.png", "ext": "png", "size": 20, "mtime": 180.0},
        ]
        with mock.patch.object(da.workspace, "list_artifacts",
                               return_value={"entries": entries}) as patched:
            result = da.dispatch("http://h", gw.mint, da.METHOD_LIBRARY,
                                 {"limit": 5}, http=gw.http)
        self.assertEqual(result["count"], 2)
        # 按 mtime 倒序
        self.assertEqual([i["path"] for i in result["items"]], ["/Users/me/b.png", "/Users/me/r.md"])
        self.assertEqual(result["items"][0]["session_id"], "s1")
        # 归档会话被跳过：只拉了两个会话的消息
        self.assertEqual(len(result["sessions"]), 2)
        self.assertEqual(patched.call_count, 1, "第二个会话的候选与第一个重复，但仍核对了一次")
        session_calls = [c for c in gw.calls if "/api/sessions/s1/messages" in c[1]]
        self.assertEqual(len(session_calls), 1)
        session_call = session_calls[0][1]
        self.assertEqual(q(session_call)["order"], ["oldest"])
        self.assertEqual(q(session_call)["include_compacted"], ["true"])
        self.assertEqual(q(session_call)["profile"], ["default"])
        self.assertFalse(any("/api/sessions/s3/messages" in c[1] for c in gw.calls),
                         "归档会话不发消息请求")
        self.assertEqual(len(set(gw.tickets)), len(gw.tickets), "票据一次性，不得复用")

    def test_hidden_directory_paths_are_not_library_items(self):
        self.assertFalse(da._visible_artifact_path("/Users/me/.hermes/config.yaml"))
        self.assertFalse(da._visible_artifact_path("/Users/me/.config/app/x.png"))
        self.assertTrue(da._visible_artifact_path("/Users/me/out/report.md"))
        self.assertTrue(da._visible_artifact_path("/Users/me/.env.md"), "隐藏目录才跳过，文件名规则交给 workspace")

    def test_library_session_messages_404_is_tolerated(self):
        gw = FakeGateway(routes={
            "/api/profiles/active": (200, {"active": "default"}),
            "/api/sessions": (200, {"sessions": [{"id": "gone", "title": "x"}]}),
            "/api/sessions/gone/messages": (404, {"detail": "not_found"}),
        })
        with mock.patch.object(da.workspace, "list_artifacts") as patched:
            result = da.dispatch("http://h", gw.mint, da.METHOD_LIBRARY, {}, http=gw.http)
        self.assertEqual(result["items"], [])
        patched.assert_not_called()


class ScopedGateway(FakeGateway):
    """记录了每次取票的 (profile 作用域, purpose)，供按 profile 取票的方法测试。"""

    def __init__(self, responses=None, routes=None):
        super().__init__(responses, routes)
        self.scopes = []

    def mint_scoped(self, scope, purpose):
        with self._lock:
            self.scopes.append((scope, purpose))
        return self._next_ticket()


class ProfileDetailTests(unittest.TestCase):
    def test_detail_aggregates_sections_with_profile_scoped_tickets(self):
        # 十个属性接口并发取，按 URL 路由应答；先串行确认 profile 存在。
        gw = ScopedGateway(routes={
            "/api/profiles": (200, {"profiles": [
                {"name": "default", "is_default": True},
                {"name": "work", "description": "工作报告",
                 "ui_meta": {"hermes-bots": {"title": "Work", "color": "#112233"}}},
            ]}),
            "/api/profiles/work/soul": (200, {"content": "soul body", "exists": True}),
            "/api/skills": (200, [{"name": "apple-notes", "enabled": True, "usage": 3,
                                   "secret": "drop"}]),
            "/api/tools/toolsets": (200, [{"name": "web", "label": "Web", "enabled": True,
                                           "available": True, "extra": 1}]),
            "/api/mcp/servers": (200, {"servers": [
                {"name": "blender", "enabled": True, "transport": "stdio",
                 "env": {"K": "***"}}]}),
            "/api/dashboard/plugins": (200, [
                {"name": "hermes-mobile-partner", "label": "伴侣", "version": "0.2.7",
                 "path": "/x"}]),
            "/api/cron/jobs": (200, [
                {"id": "j1", "name": "晨报", "prompt": "big prompt",
                 "schedule_display": "每天 9:00", "enabled": True, "state": "scheduled"}]),
            "/api/memory": (200, {"active": "", "providers": [{"name": "mem0"}],
                                  "builtin_files": {"memory": 2, "user": 1}}),
            "/api/analytics/usage": (200, {
                "totals": {"total_input": 10, "total_output": 20, "total_sessions": 1},
                "period_days": 30}),
            "/api/messaging/platforms": (200, {"platforms": [
                {"id": "telegram", "name": "Telegram", "configured": False,
                 "enabled": False, "env_vars": ["TG_TOKEN"]}]}),
            "/api/model/options": (200, {"providers": [
                {"slug": "agnes", "name": "Agnes", "models": ["m1"],
                 "is_current": True, "pricing": {"x": 1}}]}),
        })
        result = da.dispatch("http://h", gw.mint, da.METHOD_PROFILE, {"name": "work"},
                             http=gw.http, mint_scoped=gw.mint_scoped)
        self.assertEqual(result["profile"]["name"], "work")
        self.assertEqual(result["soul"]["content"], "soul body")
        self.assertEqual(result["skills"], [{"name": "apple-notes", "enabled": True, "usage": 3}])
        self.assertEqual(result["toolsets"], [{"name": "web", "label": "Web", "enabled": True,
                                               "available": True}])
        self.assertEqual(result["mcp_servers"], [{"name": "blender", "enabled": True,
                                                  "transport": "stdio"}])
        self.assertEqual(result["plugins"], [{"name": "hermes-mobile-partner", "label": "伴侣",
                                              "version": "0.2.7"}])
        self.assertEqual(result["routines"][0]["id"], "j1")
        self.assertNotIn("prompt", result["routines"][0], "例行任务列表不把整段提示词塞进帧")
        self.assertEqual(result["memory"]["builtin_files"], {"memory": 2, "user": 1})
        self.assertEqual(result["memory"]["providers"], ["mem0"])
        self.assertEqual(result["usage"]["totals"]["total_input"], 10)
        self.assertEqual(result["usage"]["period_days"], 30)
        self.assertEqual(result["platforms"], [{"id": "telegram", "name": "Telegram",
                                                "configured": False, "enabled": False}])
        self.assertEqual(result["models"]["providers"][0]["slug"], "agnes")
        self.assertNotIn("pricing", result["models"]["providers"][0])
        # 第一个请求是不带 profile 的列表；其余 10 个都按目标 profile 取票并带 ?profile=
        # （这 10 个并发发出，到达顺序不定，所以按集合断言而不是按下标）。
        self.assertEqual(len(gw.calls), 11)
        first = gw.calls[0]
        self.assertEqual(urllib.parse.urlsplit(first[1]).path, "/api/profiles")
        self.assertEqual(gw.scopes[0], (None, "native-http"))
        self.assertEqual(len(gw.scopes), 11)
        for scope in gw.scopes[1:]:
            self.assertEqual(scope, ("work", "native-http"))
        for call in gw.calls[1:]:
            if not call[1].endswith("/soul"):
                self.assertEqual(q(call[1]).get("profile"), ["work"], call[1])
        self.assertEqual(len(set(gw.tickets)), len(gw.tickets), "票据一次性，不得复用")

    def test_detail_unknown_profile_rejected_before_other_calls(self):
        gw = ScopedGateway([(200, {"profiles": [{"name": "default"}]})])
        with self.assertRaises(da.DesktopApiError) as ctx:
            da.dispatch("http://h", gw.mint, da.METHOD_PROFILE, {"name": "ghost"},
                        http=gw.http, mint_scoped=gw.mint_scoped)
        self.assertEqual(ctx.exception.code, "NOT_FOUND")
        self.assertEqual(len(gw.calls), 1)

    def test_detail_bad_name_rejected_before_http(self):
        gw = ScopedGateway([])
        for bad in ("..", "A/B", "", "x" * 60, "中文"):
            with self.assertRaises(da.DesktopApiError) as ctx:
                da.dispatch("http://h", gw.mint, da.METHOD_PROFILE, {"name": bad},
                            http=gw.http, mint_scoped=gw.mint_scoped)
            self.assertEqual(ctx.exception.code, "BAD_ARG")
        self.assertEqual(gw.calls, [])


class ProfileCreateTests(unittest.TestCase):
    def test_create_posts_with_create_ticket_and_writes_ui_meta(self):
        gw = ScopedGateway([(200, {"ok": True, "name": "triage", "warnings": ["w"], "model_set": True})])
        configured = []

        def configure(name, ui_meta):
            configured.append((name, ui_meta))
            return {"ok": True}

        result = da.dispatch("http://h", gw.mint, da.METHOD_PROFILE_CREATE, {
            "name": "triage", "description": " 分拣邮件 ", "display_name": "Triage",
            "color": "#4F7CFF", "clone_from": "default", "no_skills": False,
            "share_auth": True, "soul": "soul\nbody\n", "provider": "agnes-ai", "model": "m1",
        }, http=gw.http, mint_scoped=gw.mint_scoped, configure=configure)
        self.assertTrue(result["ok"])
        self.assertEqual(result["name"], "triage")
        self.assertEqual(result["warnings"], ["w"])
        self.assertTrue(result["ui_meta_applied"])
        self.assertEqual(len(gw.calls), 1)
        method, url, headers, body = gw.calls[0]
        self.assertEqual(method, "POST")
        self.assertTrue(url.endswith("/api/profiles"))
        self.assertEqual(gw.scopes, [(None, "native-profile-create")])
        sent = json.loads(body)
        self.assertEqual(sent["name"], "triage")
        self.assertEqual(sent["description"], "分拣邮件")
        self.assertEqual(sent["clone_from"], "default")
        self.assertFalse(sent["no_skills"])
        self.assertTrue(sent["share_auth"])
        self.assertEqual(sent["soul"], "soul\nbody\n")
        self.assertEqual(sent["provider"], "agnes-ai")
        self.assertEqual(sent["model"], "m1")
        self.assertEqual(configured[0][0], "triage")
        bots = configured[0][1]["hermes-bots"]
        self.assertEqual(bots["title"], "Triage")
        self.assertEqual(bots["color"], "#4f7cff")
        self.assertEqual(bots["shape"], "circle")

    def test_create_without_optional_fields(self):
        gw = ScopedGateway([(200, {"ok": True, "name": "fresh"})])
        configured = []
        result = da.dispatch("http://h", gw.mint, da.METHOD_PROFILE_CREATE,
                             {"name": "fresh", "clone_from": "", "share_auth": False},
                             http=gw.http, mint_scoped=gw.mint_scoped,
                             configure=lambda n, u: configured.append((n, u)))
        body = json.loads(gw.calls[0][3])
        self.assertEqual(body, {"name": "fresh", "no_skills": False, "share_auth": False})
        self.assertTrue(result["ok"])
        self.assertFalse(result["ui_meta_applied"])
        self.assertEqual(configured, [], "没填显示名/颜色就不写 ui_meta")

    def test_create_ui_meta_failure_does_not_fail_creation(self):
        gw = ScopedGateway([(200, {"ok": True, "name": "triage"})])

        def fail(name, ui_meta):
            raise da.DesktopApiError("GATEWAY_WS_REFUSED", "ws down")

        result = da.dispatch("http://h", gw.mint, da.METHOD_PROFILE_CREATE,
                             {"name": "triage", "display_name": "T"}, http=gw.http,
                             mint_scoped=gw.mint_scoped, configure=fail)
        self.assertTrue(result["ok"])
        self.assertFalse(result["ui_meta_applied"])
        self.assertEqual(result["ui_meta_error"], "ws down")

    def test_create_validates_before_http(self):
        gw = ScopedGateway([])
        cases = [
            {"name": "Bad Name"},
            {"name": "ok", "color": "blue"},
            {"name": "ok", "provider": "p"},
            {"name": "ok", "model": "m"},
            {"name": "ok", "clone_from": "../x"},
        ]
        for params in cases:
            with self.assertRaises(da.DesktopApiError) as ctx:
                da.dispatch("http://h", gw.mint, da.METHOD_PROFILE_CREATE, params,
                            http=gw.http, mint_scoped=gw.mint_scoped)
            self.assertEqual(ctx.exception.code, "BAD_ARG", params)
        self.assertEqual(gw.calls, [])


class ProfileUpdateTests(unittest.TestCase):
    def _row(self):
        return {"profiles": [{"name": "work", "ui_meta": {"hermes-bots": {
            "shape": "circle", "imageKind": "shape", "color": "#000000", "created": 1}}}]}

    def test_update_applies_sections_independently_and_merges_ui_meta(self):
        gw = ScopedGateway([
            (200, self._row()),
            (200, {"ok": True}),
            (200, {"ok": True}),
            (200, {"ok": True, "provider": "agnes-ai", "model": "m2"}),
        ])
        configured = []

        def configure(name, ui_meta):
            configured.append((name, ui_meta))
            return {"ok": True}

        result = da.dispatch("http://h", gw.mint, da.METHOD_PROFILE_UPDATE, {
            "name": "work", "display_name": "工作", "color": "#4f7cff",
            "description": "new desc", "soul": "new soul\n",
            "provider": "agnes-ai", "model": "m2",
        }, http=gw.http, mint_scoped=gw.mint_scoped, configure=configure)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["updated"], ["ui_meta", "description", "soul", "model"])
        self.assertEqual(result["errors"], {})
        self.assertEqual(len(configured), 1)
        bots = configured[0][1]["hermes-bots"]
        self.assertEqual(bots["title"], "工作")
        self.assertEqual(bots["color"], "#4f7cff")
        self.assertEqual(bots["shape"], "circle", "合并保留桌面端已有的头像字段")
        self.assertEqual(bots["created"], 1)
        # REST 写都按 work 取票且行级作用域一致
        self.assertEqual(gw.scopes, [
            (None, "native-http"),
            ("work", "native-http"),
            ("work", "native-http"),
            ("work", "native-http"),
        ])
        self.assertEqual([c[0] for c in gw.calls[1:]], ["PUT", "PUT", "PUT"])
        self.assertTrue(gw.calls[1][1].endswith("/api/profiles/work/description"))
        self.assertEqual(json.loads(gw.calls[1][3]), {"description": "new desc"})
        self.assertTrue(gw.calls[2][1].endswith("/api/profiles/work/soul"))
        self.assertEqual(json.loads(gw.calls[2][3]), {"content": "new soul\n"})
        self.assertTrue(gw.calls[3][1].endswith("/api/profiles/work/model"))
        self.assertEqual(json.loads(gw.calls[3][3]), {"provider": "agnes-ai", "model": "m2"})

    def test_update_reports_partial_failures_without_hiding_others(self):
        gw = ScopedGateway([(200, self._row()), (200, {"ok": True})])
        result = da.dispatch("http://h", gw.mint, da.METHOD_PROFILE_UPDATE,
                             {"name": "work", "display_name": "W", "description": "d"},
                             http=gw.http, mint_scoped=gw.mint_scoped,
                             configure=mock.Mock(side_effect=RuntimeError("ws down")))
        self.assertFalse(result["ok"])
        self.assertEqual(result["updated"], ["description"])
        self.assertIn("ui_meta", result["errors"])
        self.assertIn("ws down", result["errors"]["ui_meta"])

    def test_update_requires_at_least_one_field(self):
        gw = ScopedGateway([])
        with self.assertRaises(da.DesktopApiError) as ctx:
            da.dispatch("http://h", gw.mint, da.METHOD_PROFILE_UPDATE, {"name": "work"},
                        http=gw.http, mint_scoped=gw.mint_scoped)
        self.assertEqual(ctx.exception.code, "BAD_ARG")


class ProfileDeleteTests(unittest.TestCase):
    def test_default_profile_cannot_be_deleted(self):
        gw = ScopedGateway([])
        with self.assertRaises(da.DesktopApiError) as ctx:
            da.dispatch("http://h", gw.mint, da.METHOD_PROFILE_DELETE, {"name": "default"},
                        http=gw.http, mint_scoped=gw.mint_scoped)
        self.assertEqual(ctx.exception.code, "BAD_ARG")
        self.assertEqual(gw.calls, [])

    def test_delete_uses_registry_ticket_bound_to_target(self):
        gw = ScopedGateway([(200, {"ok": True, "path": "/home/u/.hermes/profiles/work"})])
        result = da.dispatch("http://h", gw.mint, da.METHOD_PROFILE_DELETE, {"name": "work"},
                             http=gw.http, mint_scoped=gw.mint_scoped)
        self.assertEqual(result, {"ok": True, "name": "work"})
        method, url, _, body = gw.calls[0]
        self.assertEqual(method, "DELETE")
        self.assertTrue(url.endswith("/api/profiles/work"))
        self.assertIsNone(body)
        self.assertEqual(gw.scopes, [("work", "native-profile-registry")])

    def test_delete_reports_settlement_pending(self):
        gw = ScopedGateway([(200, {"ok": True, "settlement_pending": True})])
        result = da.dispatch("http://h", gw.mint, da.METHOD_PROFILE_DELETE, {"name": "work"},
                             http=gw.http, mint_scoped=gw.mint_scoped)
        self.assertTrue(result["settlement_pending"])


class ProfileToggleTests(unittest.TestCase):
    def test_skill_toggle_scoped_to_target_profile(self):
        gw = ScopedGateway([(200, {"ok": True})])
        result = da.dispatch("http://h", gw.mint, da.METHOD_PROFILE_SKILL,
                             {"name": "work", "skill": "apple-notes", "enabled": False},
                             http=gw.http, mint_scoped=gw.mint_scoped)
        self.assertEqual(result, {"ok": True, "name": "work", "skill": "apple-notes",
                                  "enabled": False})
        method, url, _, body = gw.calls[0]
        self.assertEqual(method, "PUT")
        self.assertTrue(url.startswith("http://h/api/skills/toggle?"))
        self.assertEqual(q(url).get("profile"), ["work"])
        self.assertEqual(json.loads(body), {"name": "apple-notes", "enabled": False})
        self.assertEqual(gw.scopes, [("work", "native-http")])

    def test_toolset_toggle_scoped_to_target_profile(self):
        gw = ScopedGateway([(200, {"ok": True})])
        result = da.dispatch("http://h", gw.mint, da.METHOD_PROFILE_TOOLSET,
                             {"name": "work", "toolset": "web", "enabled": True},
                             http=gw.http, mint_scoped=gw.mint_scoped)
        self.assertTrue(result["ok"])
        method, url, _, body = gw.calls[0]
        self.assertEqual(method, "PUT")
        self.assertTrue(url.startswith("http://h/api/tools/toolsets/web?"))
        self.assertEqual(q(url).get("profile"), ["work"])
        self.assertEqual(json.loads(body), {"enabled": True})

    def test_toggle_requires_bool_enabled(self):
        gw = ScopedGateway([])
        for method in (da.METHOD_PROFILE_SKILL, da.METHOD_PROFILE_TOOLSET):
            with self.assertRaises(da.DesktopApiError) as ctx:
                da.dispatch("http://h", gw.mint, method,
                            {"name": "work", "skill": "x", "toolset": "web", "enabled": "yes"},
                            http=gw.http, mint_scoped=gw.mint_scoped)
            self.assertEqual(ctx.exception.code, "BAD_ARG")


class ErrorFrameTests(unittest.TestCase):
    def test_error_frame_shape(self):
        frame = da.error_frame("rpc-1", "UPSTREAM_REFUSED", "主机拒绝了请求",
                               da.METHOD_ROUTINE_ACTION)
        self.assertEqual(frame["jsonrpc"], "2.0")
        self.assertEqual(frame["id"], "rpc-1")
        self.assertEqual(frame["error"]["code"], -32601)
        self.assertEqual(frame["error"]["data"]["code"], "UPSTREAM_REFUSED")
        self.assertEqual(frame["error"]["data"]["method"], da.METHOD_ROUTINE_ACTION)
        self.assertEqual(frame["error"]["data"]["source"], "hermes-mobile-partner-bridge")


if __name__ == "__main__":
    unittest.main()


class TimeoutAwareGateway(ScopedGateway):
    """记录每次 HTTP 调用传入的超时（新建 profile 要等网关预置默认插件，不能按 15s 掐断）。"""

    def __init__(self, responses):
        super().__init__(responses)
        self.timeouts = []

    def http(self, method, url, headers, body, timeout=None):
        self.timeouts.append(timeout)
        return super().http(method, url, headers, body)


class ProfileTimeoutTests(unittest.TestCase):
    def test_create_and_delete_use_dedicated_timeouts(self):
        gw = TimeoutAwareGateway([(200, {"ok": True, "name": "fresh"})])
        da.dispatch("http://h", gw.mint, da.METHOD_PROFILE_CREATE, {"name": "fresh"},
                    http=gw.http, mint_scoped=gw.mint_scoped,
                    configure=lambda name, ui_meta: {})
        self.assertEqual(gw.timeouts, [da.PROFILE_CREATE_TIMEOUT])
        self.assertGreaterEqual(da.PROFILE_CREATE_TIMEOUT, 150.0)

        gw2 = TimeoutAwareGateway([(200, {"ok": True, "name": "gone"})])
        da.dispatch("http://h", gw2.mint, da.METHOD_PROFILE_DELETE, {"name": "gone"},
                    http=gw2.http, mint_scoped=gw2.mint_scoped)
        self.assertEqual(gw2.timeouts, [da.PROFILE_DELETE_TIMEOUT])

    def test_four_argument_fake_still_works(self):
        # 测试替身 / 旧调用方只实现 4 参 http：超时参数回落，不改变行为。
        gw = ScopedGateway([(200, {"ok": True, "name": "fresh"})])
        result = da.dispatch("http://h", gw.mint, da.METHOD_PROFILE_CREATE, {"name": "fresh"},
                             http=gw.http, mint_scoped=gw.mint_scoped,
                             configure=lambda name, ui_meta: {})
        self.assertTrue(result["ok"])


class ParallelFetchTests(unittest.TestCase):
    """互不依赖的只读 GET 必须并发发出（把串行 N 个往返压成 1 个）。

    用 sleep 型假应答量真实耗时：串行跑 N 个 0.15s 的请求至少 N×0.15s，
    并发只需约 1 个 0.15s。阈值留了余量，只要求「明显小于串行下界」。
    """

    DELAY = 0.15

    def _slow(self, payload):
        def handler(method, url, headers, body):
            time.sleep(self.DELAY)
            return 200, payload
        return handler

    def test_market_fires_five_reads_concurrently(self):
        gw = FakeGateway(routes={
            "/api/profiles/active": self._slow({"active": "default"}),
            "/api/dashboard/plugins": self._slow([]),
            "/api/dashboard/plugins/hub": self._slow({"plugins": []}),
            "/api/skills": self._slow([]),
            "/api/skills/hub/official": self._slow({"skills": []}),
            "/api/mcp/servers": self._slow({"servers": []}),
        })
        started = time.monotonic()
        da.dispatch("http://h", gw.mint, da.METHOD_MARKET, {}, http=gw.http)
        elapsed = time.monotonic() - started
        self.assertEqual(len(gw.calls), 6)
        serial_lower_bound = 6 * self.DELAY
        self.assertLess(elapsed, serial_lower_bound * 0.75,
                        f"desktop.market 仍在串行等：{elapsed:.2f}s（串行下界 {serial_lower_bound:.2f}s）")

    def test_profile_detail_fires_sections_concurrently(self):
        routes = {
            "/api/profiles": self._slow({"profiles": [{"name": "work"}]}),
            "/api/profiles/work/soul": self._slow({"content": "", "exists": True}),
            "/api/skills": self._slow([]),
            "/api/tools/toolsets": self._slow([]),
            "/api/mcp/servers": self._slow({"servers": []}),
            "/api/dashboard/plugins": self._slow([]),
            "/api/cron/jobs": self._slow({"jobs": []}),
            "/api/memory": self._slow({}),
            "/api/analytics/usage": self._slow({"totals": {}}),
            "/api/messaging/platforms": self._slow({"platforms": []}),
            "/api/model/options": self._slow({"providers": []}),
        }
        gw = ScopedGateway(routes=routes)
        started = time.monotonic()
        da.dispatch("http://h", gw.mint, da.METHOD_PROFILE, {"name": "work"},
                    http=gw.http, mint_scoped=gw.mint_scoped)
        elapsed = time.monotonic() - started
        self.assertEqual(len(gw.calls), 11, "1 个存在性检查 + 10 个属性")
        serial_lower_bound = 11 * self.DELAY
        self.assertLess(elapsed, serial_lower_bound * 0.6,
                        f"desktop.profile 仍在串行等：{elapsed:.2f}s（串行下界 {serial_lower_bound:.2f}s）")

    def test_gather_raises_earliest_error_in_declared_order(self):
        def ok():
            time.sleep(0.05)
            return "ok"

        def boom(message):
            def run():
                time.sleep(0.02)
                raise da.DesktopApiError("UPSTREAM_REFUSED", message)
            return run

        with self.assertRaises(da.DesktopApiError) as ctx:
            da._gather(ok, boom("第二个失败"), boom("第三个失败"))
        self.assertEqual(ctx.exception.message, "第二个失败",
                         "并发失败按传入顺序回抛，与串行看到的错误一致")

