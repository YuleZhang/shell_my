import http.client
import json
import secrets
import threading
import unittest
from types import SimpleNamespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from codex_pool.cli import request_local
from codex_pool.config import PoolError
from codex_pool.gateway import Events, Gateway, Handler, identity, local_token
from codex_pool.state import Pool
from support import fixture


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.temp, self.config, self.balances = fixture()
        self.addCleanup(self.temp.cleanup)
        self.queries = []

        def query(account):
            self.queries.append(account)
            return self.balances[account].copy()

        self.pool = Pool(self.config, query)
        self.received = []
        self.rejections = {}
        self.mode = "json"
        self.content_type = "text/event-stream"
        case = self

        class Upstream(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                case.received.append((self.path, dict(self.headers), raw))
                account = next(a for a, key in case.config.keys.items()
                               if self.headers["Authorization"] == "Bearer " + key)
                if account in case.rejections:
                    status, body = case.rejections[account]
                    self.send_response(status)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if case.mode == "quota" or (case.mode in ("zero", "once") and len(case.received) == 1):
                    case.balances["alpha"].update(used="100", remaining="0")
                    body = json.dumps({"error": {"code": "balance_empty"}}).encode()
                    if case.mode in ("quota", "once"):
                        body = json.dumps({"error": {"code": 40005}}).encode()
                    self.send_response(429 if case.mode == "zero" else 402)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                result = {"id": "response-test", "model": "test-model", "usage": {
                    "input_tokens": 10, "output_tokens": 5, "input_tokens_details": {"cached_tokens": 2}}}
                if case.mode in ("sse", "broken", "native"):
                    body = b'data: {"type":"response.created"}\n\n'
                    if case.mode == "native":
                        item = {"id": "msg_test", "type": "message", "role": "assistant",
                            "status": "completed", "content": [{"type": "output_text",
                            "text": "pool-smoke-ok", "annotations": []}]}
                        result.update(object="response", status="completed", output=[item])
                        result["usage"]["total_tokens"] = 15
                        body = b'data: {"type":"response.created","response":{"id":"response-test"}}\n\n'
                        body += b"data: " + json.dumps({"type": "response.output_item.done", "output_index": 0,
                                                      "item": item}).encode() + b"\n\n"
                    if case.mode in ("sse", "native"):
                        body += b"data: " + json.dumps({"type": "response.completed", "response": result}).encode() + b"\n\n"
                    self.send_response(200)
                    self.send_header("Content-Type", case.content_type)
                    self.send_header("Connection", "close")
                    self.end_headers()
                    for start in range(0, len(body), 7):
                        self.wfile.write(body[start:start + 7])
                        self.wfile.flush()
                    self.close_connection = True
                else:
                    body = json.dumps(result).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        self.upstream.daemon_threads = True
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        self.token = local_token(self.config)
        self.gateway = Gateway(self.config, self.pool, self.token,
            lambda config: http.client.HTTPConnection("127.0.0.1", self.upstream.server_port, timeout=5))
        self.config.port = self.gateway.server_port
        threading.Thread(target=self.gateway.serve_forever, daemon=True).start()
        self.addCleanup(self.cleanup_servers)

    def cleanup_servers(self):
        self.gateway.shutdown()
        self.gateway.server_close()
        self.upstream.shutdown()
        self.upstream.server_close()
        self.pool.close()

    def call(self, path="/v1/responses", session="session-one", token=None, payload=None, extra_headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.gateway.server_port, timeout=5)
        headers = {"Authorization": "Bearer " + (token or self.token), "session_id": session}
        headers.update(extra_headers or {})
        raw = json.dumps(payload or {"model": "test-model", "input": secrets.token_hex(12)}).encode()
        conn.request("GET" if path.startswith("/pool/") else "POST", path,
                     body=None if path.startswith("/pool/") else raw, headers=headers)
        response = conn.getresponse()
        status, body = response.status, response.read()
        conn.close()
        return status, body, raw

    def test_manual_refresh_runs_in_background_and_coalesces_overlapping_requests(self):
        self.pool.choose("one")
        bindings = self.pool.status()["bindings"]
        self.queries.clear()
        entered, release = threading.Event(), threading.Event()
        query = self.pool.query

        def slow_query(account):
            entered.set()
            release.wait(5)
            return query(account)

        self.pool.query = slow_query
        try:
            self.assertEqual(request_local(self.config, "/pool/refresh", method="POST"), {"started": True})
            self.assertTrue(entered.wait(2))
            status = request_local(self.config, "/pool/status")
            self.assertTrue(status["refresh_in_progress"])
            self.assertEqual(status["bindings"], bindings)
            self.assertEqual(request_local(self.config, "/pool/refresh", method="POST"), {"started": False})
            self.assertFalse(self.pool.refresh_due())
        finally:
            release.set()
            self.assertTrue(self.pool.refresh_done.wait(5))
        self.assertCountEqual(self.queries, self.balances)
        status = request_local(self.config, "/pool/status")
        self.assertTrue(all(a["refresh_complete"] for a in status["accounts"]))
        self.assertFalse(self.pool.refresh_due())

    def test_manual_refresh_requires_authentication_and_empty_post(self):
        cases = [
            ("GET", self.token, None, {}, 404),
            ("POST", "invalid-token", None, {}, 401),
            ("POST", self.token, b"{}", {}, 400),
            ("POST", self.token, None, {"Transfer-Encoding": "chunked"}, 400),
            ("POST", self.token, None, {"Content-Encoding": "gzip"}, 400),
            ("POST", self.token, None, {"Content-Length": "invalid"}, 400),
        ]
        for method, token, body, extra, expected in cases:
            with self.subTest(method=method, extra=extra):
                connection = http.client.HTTPConnection("127.0.0.1", self.gateway.server_port, timeout=5)
                try:
                    connection.request(method, "/pool/refresh", body=body,
                                       headers={"Authorization": "Bearer " + token, **extra})
                    response = connection.getresponse()
                    self.assertEqual(response.status, expected)
                    response.read()
                finally:
                    connection.close()
        self.assertEqual(self.queries, [])

    def test_effort_is_reported_only_for_recognized_values(self):
        for effort in ("medium", "high", "arbitrary"):
            self.assertEqual(self.call(payload={"model": "test-model", "reasoning": {"effort": effort}})[0], 200)
        self.assertEqual(self.pool.report()["budget"]["models"][0]["efforts"],
                         {"medium": 1, "high": 1, "unknown": 1})

    def test_json_proxy_replaces_auth_and_keeps_body_out_of_database(self):
        status, body, raw = self.call()
        self.assertEqual(status, 200)
        path, headers, forwarded = self.received[0]
        self.assertEqual(path, "/v1/responses")
        self.assertEqual(forwarded, raw)
        self.assertEqual(headers["Authorization"], "Bearer " + self.config.keys["alpha"])
        rows = str([dict(r) for r in self.pool.db.execute("SELECT * FROM requests")])
        self.assertNotIn(json.loads(raw)["input"], rows)
        for key in self.config.keys.values():
            self.assertNotIn(key, rows)

    def test_status_and_resume_do_not_query_again(self):
        self.call()
        self.call(path="/pool/status")
        self.call()
        self.assertEqual(len(self.queries), 3)
        self.assertEqual(self.received[0][1]["Authorization"], self.received[1][1]["Authorization"])

    def test_diagnostics_record_phase_without_raw_exception_or_credentials(self):
        closed = threading.Event()
        secret = self.config.keys["alpha"]

        class FailingConnection:
            def request(self, *args, **kwargs):
                raise TimeoutError(secret)

            def close(self):
                closed.set()

        self.gateway.connection = lambda config: FailingConnection()
        status, _, _ = self.call()
        self.assertEqual(status, 502)
        self.assertTrue(closed.wait(2))
        rows = self.pool.report()["request_diagnostics"]
        self.assertEqual(rows[0]["phase"], "upstream_send")
        self.assertEqual(rows[0]["exception_type"], "TimeoutError")
        self.assertEqual(rows[0]["received_bytes"], 0)
        self.assertNotIn(secret, json.dumps(rows))
        self.assertEqual(rows[0]["outcome"], "upstream_timeout")

    def test_terminal_usage_is_saved_without_waiting_for_transport_eof(self):
        closed = threading.Event()
        read_count = []

        def read(size):
            read_count.append(size)
            if len(read_count) > 1:
                raise http.client.IncompleteRead(b"")
            return b'data: {"type":"response.completed","response":{"usage":{"input_tokens":7,"output_tokens":3}}}\n\n'

        response = SimpleNamespace(status=200, getheader=lambda *args: "text/event-stream", read1=read)
        self.gateway.connection = lambda config: SimpleNamespace(request=lambda *a, **kw: None,
            getresponse=lambda: response, close=closed.set)
        self.assertEqual(self.call()[0], 200)
        self.assertTrue(closed.wait(2))
        row = self.pool.db.execute('SELECT * FROM requests').fetchone()
        self.assertEqual(row["outcome"], "response.completed")
        self.assertEqual(row["input_tokens"], 7)
        self.assertEqual(len(read_count), 1)

    def test_client_disconnect_retains_usage_already_received(self):
        closed = threading.Event()

        class DisconnectingHandler(Handler):
            def setup(self):
                super().setup()
                stream = self.wfile

                class Writer:
                    def write(self, data):
                        if data.startswith(b"data:"):
                            raise BrokenPipeError(32, "synthetic disconnect")
                        return stream.write(data)

                    def __getattr__(self, name):
                        return getattr(stream, name)

                self.wfile = Writer()

        self.gateway.RequestHandlerClass = DisconnectingHandler
        for terminal in (False, True):
            closed.clear()
            content = (b'data: {"type":"response.completed","response":{"usage":{"input_tokens":7,"output_tokens":3}}}\n\n'
                       if terminal else b'data: {"type":"response.created"}\n\n')
            response = SimpleNamespace(status=200, getheader=lambda *args: "text/event-stream", read1=lambda n: content)
            self.gateway.connection = lambda config: SimpleNamespace(request=lambda *a, **kw: None,
                getresponse=lambda: response, close=closed.set)
            self.assertEqual(self.call()[0], 200)
            self.assertTrue(closed.wait(2))
            row = self.pool.db.execute('SELECT * FROM requests ORDER BY started DESC LIMIT 1').fetchone()
            self.assertEqual(row["outcome"], "response.completed" if terminal else "client_disconnected")
            self.assertEqual(row["input_tokens"], 7 if terminal else None)
            diagnostic = self.pool.db.execute('SELECT * FROM request_diagnostics WHERE request_id=?', (row["id"],)).fetchone()
            self.assertEqual(diagnostic["phase"], "downstream_write")
            self.assertEqual(diagnostic["exception_type"], "BrokenPipeError")

    def test_report_period_filter_is_read_only(self):
        self.call()
        queries = len(self.queries)
        status, raw, _ = self.call(path="/pool/report?period=week")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["budget"]["period"], "week")
        self.assertEqual(self.call(path="/pool/report?period=invalid")[0], 400)
        self.assertEqual(len(self.queries), queries)

    def test_month_report_contains_only_quota_facts_and_rejects_invalid_months(self):
        import datetime as dt
        month = dt.datetime.now().strftime("%Y-%m")
        self.call()
        queries = len(self.queries)
        status, raw, _ = self.call(path="/pool/report?month=" + month)
        self.assertEqual(status, 200)
        data = json.loads(raw)
        self.assertEqual(set(data), {"monthly_actual"})
        self.assertEqual(data["monthly_actual"]["month"], month)
        self.assertIsNone(data["monthly_actual"]["confirmed_total"])
        for query in ("month=2026-13", "month=", "month=2026-1", "month=9999-12",
                      "month=2026-12&period=week", "month=2026-12&month=2026-11"):
            self.assertEqual(self.call(path="/pool/report?" + query)[0], 400)
        self.assertEqual(len(self.queries), queries)

    def test_zero_rejection_switches_once_and_queries_only_old_account(self):
        self.mode = "zero"
        status, _, _ = self.call()
        self.assertEqual(status, 200)
        self.assertEqual(len(self.received), 2)
        self.assertCountEqual(self.queries[:3], ["alpha", "beta", "reserve"])
        self.assertEqual(self.queries[3:], ["alpha"])
        self.assertEqual(self.received[1][1]["Authorization"], "Bearer " + self.config.keys["beta"])

    def test_402_switches_and_queries_only_failed_account(self):
        self.mode = "once"
        status, _, raw = self.call()
        self.assertEqual(status, 200)
        self.assertEqual(len(self.received), 2)
        self.assertEqual(self.queries[3:], ["alpha"])
        self.assertTrue(all(request[2] == raw for request in self.received))
        self.assertEqual(self.pool.report()["switches"][0]["new_account"], "beta")
        self.assertEqual(self.pool.report()["budget"]["failure_reasons"], {"balance_exhausted": 1})

    def test_402_switches_despite_positive_balance(self):
        self.pool.choose("session-one")
        self.queries.clear()
        self.rejections["alpha"] = (402, b'Payment Required')
        status, _, raw = self.call()
        self.assertEqual(status, 200)
        self.assertEqual(self.queries, ["alpha"])
        self.assertEqual(len(self.received), 2)
        self.assertTrue(all(request[2] == raw for request in self.received))
        self.assertEqual(self.pool.report()["switches"][0]["new_account"], "beta")
        account = next(a for a in self.pool.status()["accounts"] if a["id"] == "alpha")
        self.assertTrue(account["exhausted"])
        self.assertEqual(account["remaining"], "90")
        self.assertEqual(self.pool.report()["budget"]["failure_reasons"], {"balance_exhausted": 1})
        self.assertEqual(self.call()[0], 200)
        self.assertEqual(self.received[-1][1]["Authorization"], "Bearer " + self.config.keys["beta"])

    def test_402_switches_despite_failed_quota_query(self):
        self.pool.choose("session-one")
        self.rejections["alpha"] = (402, b'Payment Required')
        with patch.object(self.pool, "query", side_effect=PoolError("synthetic failure")) as query:
            self.assertEqual(self.call()[0], 200)
            query.assert_called_once_with("alpha")
        self.assertEqual(len(self.received), 2)
        self.assertEqual(self.pool.report()["switches"][0]["new_account"], "beta")
        account = next(a for a in self.pool.status()["accounts"] if a["id"] == "alpha")
        self.assertTrue(account["exhausted"])
        self.assertTrue(account["quota_error"])

    def test_non_quota_rejection_does_not_query_or_retry(self):
        self.pool.choose("session-one")
        self.queries.clear()
        for status in (401, 403, 429, 500):
            self.rejections["alpha"] = (status, b'Request rejected')
            self.assertEqual(self.call()[0], status)
        self.assertEqual(len(self.received), 4)
        self.assertEqual(self.queries, [])
        self.assertEqual(self.pool.report()["switches"], [])

    def test_multiple_quota_rejections_reach_third_account_from_cache(self):
        self.pool.choose("session-one")
        self.queries.clear()
        for account in ("alpha", "beta"):
            self.rejections[account] = (402, b'Payment Required')
        status, _, raw = self.call()
        self.assertEqual(status, 200)
        self.assertEqual(self.queries, ["alpha", "beta"])
        self.assertEqual([r[1]["Authorization"] for r in self.received],
                         ["Bearer " + self.config.keys[a] for a in ("alpha", "beta", "reserve")])
        self.assertTrue(all(request[2] == raw for request in self.received))

    def test_quota_rejections_try_each_account_once_and_report_switches(self):
        from codex_pool.report import render_report
        self.config.zero_codes = ["40005"]
        self.mode = "quota"
        status, body, _ = self.call()
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(body)["error"]["code"], "pool_unavailable_check_status")
        self.assertEqual(len(self.received), 3)
        self.assertEqual(self.queries[3:], ["alpha", "beta", "reserve"])
        self.assertEqual(len({r[1]["Authorization"] for r in self.received}), 3)
        report = self.pool.report()
        self.assertEqual(report["budget"]["failure_reasons"], {"balance_exhausted": 3})
        self.assertEqual([(r["old_account"], r["new_account"]) for r in report["switches"]],
                         [("beta", "reserve"), ("alpha", "beta")])
        self.assertIn("额度耗尽拒绝 3 次，账户切换 2 次", render_report(report))

    def test_confirmed_quota_error_formats(self):
        from codex_pool.gateway import quota_rejected
        for raw in (b'{"error":{"code":"40005"}}', b'{"code":40005}',
                    b'{"error":{"message":"API Key quota has been exhausted. | Used 101 of 100"}}',
                    b'API Key quota has been exhausted. [code=40005]'):
            self.assertTrue(quota_rejected(402, raw, ["40005"]))
            self.assertTrue(quota_rejected(402, raw, []))
            for status in (401, 403, 429, 500):
                self.assertFalse(quota_rejected(status, raw, ["40005"]))
        for raw in (b'', b'Payment Required', b'{"error":{"code":40006}}', b'[]', b'{"error":null}'):
            self.assertTrue(quota_rejected(402, raw, []))

    def test_sse_usage_and_no_replay_after_partial_stream(self):
        self.mode = "sse"
        status, body, _ = self.call()
        self.assertEqual(status, 200)
        self.assertIn(b"response.completed", body)
        self.assertEqual(self.pool.report()["by_day_account_model"][0]["input_tokens"], 10)
        self.mode = "broken"
        self.call()
        self.assertEqual(len(self.received), 2)
        row = self.pool.db.execute("SELECT * FROM requests ORDER BY started DESC").fetchone()
        self.assertEqual(row["outcome"], "stream_incomplete")
        self.assertIsNone(row["input_tokens"])

    def test_compaction_auth_and_server_side_reference_boundary(self):
        self.assertEqual(self.call(path="/v1/responses/compact")[0], 200)
        self.assertEqual(self.call(token=secrets.token_urlsafe(32))[0], 401)
        self.assertEqual(self.call(payload={"model": "test-model", "previous_response_id": "old"})[0], 400)
        self.assertEqual(len(self.received), 1)

    def test_sse_parser_accepts_split_crlf(self):
        events = Events()
        stream = b'data: {"type":"response.completed","response":{"usage":{"input_tokens":3}}}\r\n\r\n'
        for byte in stream:
            events.feed(bytes([byte]))
        self.assertEqual(events.response["usage"]["input_tokens"], 3)

    def test_native_thread_resume_fork_and_subagent_share_binding(self):
        def payload(thread, parent=None, fork=None):
            metadata = {"thread_id": thread, "session_id": "cache-" + thread}
            if parent:
                metadata["x-codex-parent-thread-id"] = parent
            if fork:
                metadata["x-codex-turn-metadata"] = json.dumps({"forked_from_thread_id": fork})
            return {"model": "test-model", "client_metadata": metadata, "input": []}

        self.call(payload=payload("native-root"))
        self.call(payload=payload("native-child", parent="native-root"))
        self.call(payload=payload("native-fork", fork="native-root"))
        self.call(payload=payload("native-root"))
        self.assertEqual(len({request[1]["Authorization"] for request in self.received}), 1)
        self.assertEqual(len(self.pool.status()["bindings"]), 1)
        self.assertEqual(identity({}, {"thread-id": "thread", "session-id": "cache"})[0], "thread")

    def test_mixed_case_sse_type_and_native_protocol_headers(self):
        self.mode = "sse"
        self.content_type = "Text/Event-Stream; charset=utf-8"
        native = {"Accept": "text/event-stream", "x-codex-turn-state": "state",
            "x-codex-routing-hint": "hint", "x-codex-beta-features": "feature",
            "x-codex-installation-id": "installation", "x-responsesapi-include-timing-metrics": "true"}
        status, body, _ = self.call(extra_headers={**native, "x-api-key": "unused-test-value"})
        self.assertEqual(status, 200)
        self.assertIn(b"response.completed", body)
        headers = self.received[0][1]
        for key, value in native.items():
            self.assertEqual(headers[key], value)
        self.assertNotIn("x-api-key", headers)
        self.assertEqual(self.pool.report()["by_day_account_model"][0]["input_tokens"], 10)


if __name__ == "__main__":
    unittest.main()
