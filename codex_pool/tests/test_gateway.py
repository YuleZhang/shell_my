import http.client
import json
import secrets
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from codex_pool.gateway import Events, Gateway, identity, local_token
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
                if case.mode == "zero" and len(case.received) == 1:
                    case.balances["alpha"].update(used="100", remaining="0")
                    body = json.dumps({"error": {"code": "balance_empty"}}).encode()
                    self.send_response(429)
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

    def test_report_period_filter_is_read_only(self):
        self.call()
        queries = len(self.queries)
        status, raw, _ = self.call(path="/pool/report?period=week")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["budget"]["period"], "week")
        self.assertEqual(self.call(path="/pool/report?period=invalid")[0], 400)
        self.assertEqual(len(self.queries), queries)

    def test_zero_rejection_switches_once_and_queries_only_old_account(self):
        self.mode = "zero"
        status, _, _ = self.call()
        self.assertEqual(status, 200)
        self.assertEqual(len(self.received), 2)
        self.assertCountEqual(self.queries[:3], ["alpha", "beta", "reserve"])
        self.assertEqual(self.queries[3:], ["alpha"])
        self.assertEqual(self.received[1][1]["Authorization"], "Bearer " + self.config.keys["beta"])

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
