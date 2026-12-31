"""Loopback HTTP Responses gateway. Request bodies are never persisted or logged."""

import fcntl
import hmac
import http.client
import json
import os
import re
import secrets
import threading
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs

from .config import PoolError, private_read
from .state import Pool


MAX_BODY = 64 * 1024 * 1024
MAX_EVENT = 16 * 1024 * 1024


def quota_rejected(status, raw, codes):
    if status == 402:
        return True
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        payload = raw.decode("utf-8", "replace")
    error = payload.get("error", payload) if isinstance(payload, dict) else payload
    code = error.get("code") if isinstance(error, dict) else None
    return isinstance(code, (str, int)) and str(code) in codes and str(code) != "40005"


def identity(payload, headers):
    metadata = payload.get("client_metadata") or {}
    if not isinstance(metadata, dict):
        raise ValueError
    turn = metadata.get("x-codex-turn-metadata") or headers.get("x-codex-turn-metadata") or "{}"
    if not isinstance(turn, str) or len(turn) > 65536:
        raise ValueError
    turn = json.loads(turn)
    if not isinstance(turn, dict):
        raise ValueError
    session = (metadata.get("thread_id") or headers.get("thread-id")
               or metadata.get("session_id") or headers.get("session-id") or headers.get("session_id"))
    parent = (headers.get("X-Codex-Pool-Parent") or metadata.get("x-codex-parent-thread-id")
              or headers.get("x-codex-parent-thread-id") or turn.get("parent_thread_id")
              or turn.get("forked_from_thread_id"))
    group = headers.get("X-Codex-Pool-Group")
    for value in (session, group, parent):
        if value is not None and (not isinstance(value, str)
                or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", value)):
            raise ValueError
    return session, group, parent


class Events:
    def __init__(self):
        self.buffer = b""
        self.response = None
        self.outcome = "stream_incomplete"
        self.count = 0
        self.last_type = None

    def feed(self, chunk):
        self.buffer += chunk
        # Normalize CRLF after assembling chunks, including a split CRLF.
        self.buffer = self.buffer.replace(b"\r\n", b"\n")
        while b"\n\n" in self.buffer:
            block, self.buffer = self.buffer.split(b"\n\n", 1)
            if len(block) > MAX_EVENT:
                continue
            data = b"\n".join(line[5:].lstrip() for line in block.split(b"\n") if line.startswith(b"data:"))
            try:
                event = json.loads(data, parse_float=Decimal)
            except (ValueError, UnicodeError):
                continue
            self.count += 1
            kind = event.get("type") if isinstance(event, dict) else None
            self.last_type = kind if kind in {
                "response.created", "response.in_progress", "response.output_item.added",
                "response.output_item.done", "response.content_part.added", "response.content_part.done",
                "response.output_text.delta", "response.output_text.done", "response.function_call_arguments.delta",
                "response.function_call_arguments.done", "response.reasoning_summary_text.delta",
                "response.reasoning_summary_text.done", "response.completed", "response.incomplete",
                "response.failed", "error"} else "other"
            if isinstance(event, dict) and event.get("type") in (
                    "response.completed", "response.incomplete", "response.failed"):
                self.response = event.get("response")
                self.outcome = event["type"]
        if len(self.buffer) > MAX_EVENT:
            # Oversized accounting event: keep forwarding, but retain unknown usage.
            self.buffer = b""


def connect(config):
    url = urlsplit(config.upstream)
    return http.client.HTTPSConnection(url.hostname, url.port or 443, timeout=300)


def local_token(config):
    path = config.state_dir / "gateway.key"
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        token = private_read(path).strip()
    else:
        token = secrets.token_urlsafe(32)
        with os.fdopen(fd, "w") as stream:
            stream.write(token + "\n")
    if len(token) < 32 or any(c.isspace() for c in token):
        raise PoolError("Invalid local gateway credential")
    return token


class Gateway(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, config, pool, token, connection=connect):
        self.config, self.pool, self.token = config, pool, token
        self.connection = connection
        super().__init__(("127.0.0.1", config.port), Handler)

    def handle_error(self, request, client_address):
        # Base implementation prints exception text, which may contain upstream secrets.
        pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(300)

    def send_json(self, status, data):
        body = json.dumps(data, ensure_ascii=True).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def error(self, status, code):
        self.send_json(status, {"error": {"type": "pool_error", "code": code,
                                         "message": code.replace("_", " ")}})

    def authorized(self):
        expected = "Bearer " + self.server.token
        received = self.headers.get("Authorization", "")
        if not hmac.compare_digest(received.encode(), expected.encode()):
            self.error(401, "invalid_gateway_credential")
            return False
        return True

    def do_GET(self):
        if not self.authorized():
            return
        if self.path == "/pool/status":
            self.send_json(200, self.server.pool.status())
        elif urlsplit(self.path).path == "/pool/report":
            params = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
            month = params.get("month", [None])[0]
            if "month" in params:
                if "period" in params or len(params["month"]) != 1:
                    self.error(400, "invalid_report_month")
                    return
                try:
                    result = self.server.pool.report(month=month)
                except ValueError:
                    self.error(400, "invalid_report_month")
                    return
                self.send_json(200, result)
                return
            period = params.get("period", ["all"])[0]
            if period not in ("week", "month", "all"):
                self.error(400, "invalid_report_period")
                return
            self.send_json(200, self.server.pool.report(period))
        elif self.path == "/v1/models":
            self.send_json(200, {"object": "list", "data": [
                {"id": self.server.config.model, "object": "model", "owned_by": "pool"}]})
        else:
            self.error(404, "unknown_endpoint")

    def do_POST(self):
        if not self.authorized():
            return
        if self.path == "/pool/refresh":
            if (self.headers.get("Transfer-Encoding")
                    or self.headers.get("Content-Encoding", "identity") != "identity"
                    or self.headers.get("Content-Length", "0") != "0"):
                self.error(400, "refresh_requires_empty_body")
                return
            started = self.server.pool.refresh_due(force=True, background=True)
            self.send_json(202, {"started": started})
            return
        if self.path not in ("/v1/responses", "/v1/responses/compact"):
            self.error(404, "unknown_endpoint")
            return
        if self.headers.get("Transfer-Encoding") or self.headers.get("Content-Encoding", "identity") != "identity":
            self.error(400, "unsupported_request_encoding")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BODY:
                raise ValueError
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError
            payload = json.loads(body)
            model = payload.get("model")
            if not isinstance(model, str) or not model or len(model) > 256:
                raise ValueError
            reasoning = payload.get("reasoning")
            effort = reasoning.get("effort") if isinstance(reasoning, dict) else None
            if effort not in ("none", "minimal", "low", "medium", "high", "xhigh"):
                effort = None
            # HTTP requests must carry context; server-side references bind credentials.
            if payload.get("previous_response_id"):
                self.error(400, "server_side_response_references_not_supported")
                return
            session, group, parent = identity(payload, self.headers)
            if not session and not group:
                self.error(400, "missing_session_id_or_explicit_pool_group")
                return
            pool = self.server.pool
            family = pool.family(session, group, parent)
            attempted = set()
            for _ in range(len(pool.ids)):
                account = pool.choose(family, attempted)
                attempted.add(account)
                if not self.relay(body, family, account, model, effort):
                    return
            self.error(503, "pool_unavailable_check_status")
        except PoolError:
            self.error(503, "pool_unavailable_check_status")
        except (ValueError, TypeError, AttributeError, UnicodeError):
            self.error(400, "invalid_request")
        except (OSError, http.client.HTTPException):
            self.close_connection = True

    def relay(self, body, family, account, model, effort):
        pool, config = self.server.pool, self.server.config
        ident = pool.begin(family, account, model, self.path, effort)
        connection = self.server.connection(config)
        started = False
        events = Events()
        phase, failure, status, received = "connect", None, None, 0
        try:
            # Forward protocol metadata; replace all credentials and transport headers.
            headers = {key: value for key, value in self.headers.items()
                       if key.lower() in {"openai-beta", "session_id", "session-id", "thread-id",
                                          "conversation_id", "originator", "x-client-request-id",
                                          "x-codex-turn-metadata", "x-codex-parent-thread-id",
                                          "x-openai-subagent", "x-codex-window-id", "accept",
                                          "x-codex-turn-state", "x-codex-routing-hint",
                                          "x-codex-beta-features", "x-codex-installation-id",
                                          "x-responsesapi-include-timing-metrics"}}
            headers.update(config.headers)
            headers.update({"Authorization": "Bearer " + config.keys[account],
                            "Content-Type": "application/json", "Accept-Encoding": "identity"})
            base_path = urlsplit(config.upstream).path.rstrip("/")
            target = base_path + self.path[len("/v1"):]
            phase = "upstream_send"
            connection.request("POST", target, body=body, headers=headers)
            phase = "upstream_headers"
            response = connection.getresponse()
            status = response.status
            phase = "upstream_read"
            if response.status >= 300:
                raw = response.read(65536)
                if quota_rejected(response.status, raw, config.zero_codes):
                    pool.finish(ident, "balance_exhausted")
                    pool.exhausted(account)
                    pool.refresh_one(account, "switch")
                    return True
                pool.finish(ident, "upstream_rejected_%d" % response.status)
                self.error(response.status if response.status >= 400 else 502, "upstream_request_rejected")
                return False
            content_type = response.getheader("Content-Type", "application/json")
            streaming = content_type.split(";", 1)[0].strip().lower() == "text/event-stream"
            if not streaming:
                raw = response.read(MAX_BODY + 1)
                received = len(raw)
                if len(raw) > MAX_BODY:
                    raise PoolError("Response too large")
                try:
                    result = json.loads(raw, parse_float=Decimal)
                except ValueError:
                    result = None
                pool.finish(ident, "completed" if isinstance(result, dict) else "invalid_response", result)
                phase = "downstream_write"
                self.send_response(response.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                started = True
                self.wfile.write(raw)
            else:
                phase = "downstream_write"
                self.send_response(response.status)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                started = True
                while True:
                    phase = "upstream_read"
                    chunk = response.read1(65536)
                    if not chunk:
                        break
                    events.feed(chunk)
                    received += len(chunk)
                    phase = "downstream_write"
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    if events.response is not None:
                        break
                pool.finish(ident, events.outcome, events.response)
            self.close_connection = True
        except (OSError, http.client.HTTPException, PoolError) as error:
            failure = error
            outcome = (events.outcome if events.response is not None else
                       "client_disconnected" if phase == "downstream_write" else
                       "upstream_timeout" if isinstance(error, TimeoutError) else
                       "upstream_transport_error" if phase.startswith("upstream_") else "gateway_error")
            pool.finish(ident, outcome, events.response)
            if not started:
                self.error(502, "upstream_transport_failure_not_replayed")
            self.close_connection = True
        finally:
            pool.diagnose(ident, phase, failure, status, received, events)
            connection.close()
        return False


def serve(config):
    config.prepare_state()
    lockfile = open(config.state_dir / "gateway.lock", "a")
    try:
        fcntl.flock(lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lockfile.close()
        raise PoolError("A gateway already owns this state directory") from None
    pool = Pool(config)
    stop = threading.Event()
    server = Gateway(config, pool, local_token(config))

    def refresh():
        while not stop.is_set():
            pool.refresh_due()
            stop.wait(30)

    thread = threading.Thread(target=refresh, daemon=True)
    thread.start()
    print("Codex pool listening on loopback port %d; daily midnight and Monday 08:00 refresh use system local time" % config.port, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()
        thread.join(timeout=35)
        # Process exit closes worker connections; the next start marks unfinished rows interrupted.
        lockfile.close()
