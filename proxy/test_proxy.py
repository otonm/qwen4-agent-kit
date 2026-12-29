import http.client
import json
import socket
import threading
import time
import unittest
from unittest import mock

import proxy

KEY = "Bearer secret-key-123"
SSE_HEAD = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\nConnection: close\r\n\r\n"
TOO_LONG = "prompt is too long: 9 tokens, the limit is 1 (the request exceeds the available context size; raise --ctx)"


def response(body, status="200 OK"):
    return (f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n").encode() + body


def sse(*events):
    return b"".join(b"data: " + (e if isinstance(e, bytes) else json.dumps(e, ensure_ascii=False).encode()) + b"\n\n"
                    for e in events)


def delta(finish=None, **d):
    return {"choices": [{"index": 0, "delta": d, "finish_reason": finish}]}


def chat(*texts, stream=True, **extra):
    roles = ["user", "assistant"]
    return {"model": "m", "stream": stream, "messages": [{"role": roles[i % 2], "content": t} for i, t in enumerate(texts)],
            **extra}


class Fake:
    """A raw-socket server; `script(conn, request_head, body)` answers each connection."""

    def __init__(self):
        self.sock = socket.create_server(("127.0.0.1", 0), backlog=64)
        self.script, self.requests, self.closed = None, [], threading.Event()
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.serve, args=(conn,), daemon=True).start()

    def serve(self, conn):
        with conn, conn.makefile("rb") as f:
            head = b""
            while (line := f.readline()) not in (b"\r\n", b""):
                head += line
            length = [int(x.split(b":")[1]) for x in head.split(b"\r\n") if x.lower().startswith(b"content-length:")]
            body = f.read(length[0]) if length else b""
            self.requests.append((head, body))
            try:
                self.script(conn, head, body)
            except OSError:
                pass

    def wait_close(self, conn):
        conn.settimeout(5)
        if conn.recv(1) == b"":
            self.closed.set()


def read_all(s):
    out = b""
    while data := s.recv(65536):
        out += data
    return out


def read_until(s, marker, have=b""):
    while marker not in have:
        data = s.recv(65536)
        if not data:
            raise AssertionError(f"closed before {marker!r}: {have!r}")
        have += data
    return have


class Base(unittest.TestCase):
    lanes = 2

    def setUp(self):
        self.fake = Fake()
        self.start(f"http://127.0.0.1:{self.fake.sock.getsockname()[1]}")
        self.addCleanup(self.fake.sock.close)
        patcher = mock.patch.object(proxy, "log")
        self.log = patcher.start()
        self.addCleanup(patcher.stop)

    def start(self, url, silence=0.3, interval=0.2):
        self.public, self.internal = proxy.make_servers(url, self.lanes, ("127.0.0.1", 0), ("127.0.0.1", 0),
                                                        silence, interval)
        for server in (self.public, self.internal):
            threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)

    def connect(self, body=None, path=proxy.CHAT, method="POST", extra=""):
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        head = f"{method} {path} HTTP/1.1\r\nHost: x\r\nAuthorization: {KEY}\r\n{extra}"
        if body is not None:
            head += f"Content-Length: {len(body)}\r\n"
        s = socket.create_connection(self.public.server_address, timeout=5)
        self.addCleanup(s.close)
        s.sendall((head + "\r\n").encode() + (body or b""))
        return s

    def get(self, path):
        c = http.client.HTTPConnection(*self.internal.server_address, timeout=5)
        c.request("GET", path)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, data

    def live(self):
        return json.loads(self.get("/live")[1])["requests"]

    def ended(self, i=-1):
        for _ in range(200):
            requests = self.live()
            if requests and requests[i]["ended"]:
                return requests[i]
            time.sleep(0.01)
        self.fail("request did not end")

    def answer(self, data):
        self.fake.script = lambda conn, *_: conn.sendall(data)

    def run_chat(self, body, reply=None, path=proxy.CHAT):
        self.answer(reply or SSE_HEAD + sse(delta("stop", content="ok")))
        out = read_all(self.connect(body, path))
        self.ended()
        return out


class Forwarding(Base):
    def test_stream_and_json_are_byte_identical(self):
        for reply in (SSE_HEAD + b": keep-alive\n\n" + sse(delta("stop", content="hé"), b"[DONE]"),
                      response(b'{"choices":[{"message":{"content":"x"},"finish_reason":"stop"}]}')):
            self.answer(reply)
            self.assertEqual(read_all(self.connect(chat("q"))), reply)
            self.assertEqual(self.ended()["end"], "ok")

    def test_headers_and_target(self):
        self.answer(response(b"{}"))
        read_all(self.connect(method="GET", path="//v1/models?a=%20b",
                              extra="X-Odd: a  b\r\nConnection: keep-alive, X-Gone\r\nX-Gone: 1\r\nTE: gzip\r\n"))
        head = self.fake.requests[0][0].decode()
        self.assertTrue(head.startswith("GET //v1/models?a=%20b HTTP/1.1\r\n"))
        self.assertIn(f"Authorization: {KEY}\r\n", head)
        self.assertIn("X-Odd: a  b\r\n", head)
        self.assertIn("Connection: close\r\n", head)
        for gone in ("X-Gone:", "TE:", "Content-Length"):
            self.assertNotIn(gone, head)
        self.assertEqual(self.live(), [])

    def test_request_tag(self):
        def sent():
            head = self.fake.requests[-1][0].decode().lower().split("\r\n")
            return [h.split(": ", 1)[1] for h in head if h.startswith("x-request-tag:")]

        self.answer(response(b"{}"))
        read_all(self.connect(chat("q"), extra="x-REQUEST-tag: mine\r\nX-Request-Tag: mine2\r\n"))
        tag = self.ended()["tag"]
        self.assertRegex(tag, r"^[0-9a-f]{8}-1$")
        self.assertEqual(sent(), [tag])
        self.assertEqual(json.loads(self.get("/live/1")[1])["tag"], tag)
        read_all(self.connect(chat("q"), proxy.MESSAGES))
        self.assertEqual(sent(), [tag[:-1] + "2"])
        read_all(self.connect(b"{}", "/v1/other", extra="X-Request-Tag: mine\r\n"))  # not captured: untouched
        self.assertEqual(sent(), ["mine"])
        self.assertNotEqual(proxy.Store(1).run, proxy.Store(1).run)

    def test_pieces_arrive_at_once(self):
        got = threading.Event()
        parts = [SSE_HEAD[:10], SSE_HEAD[10:], b": a\n\n", b"data: {", b"}\n\n"]

        def script(conn, *_):
            for part in parts:
                got.clear()
                conn.sendall(part)
                if not got.wait(2):
                    return

        self.fake.script = script
        s = self.connect(chat("q"))
        seen = b""
        for part in parts:
            seen = read_until(s, part, seen)
            got.set()
        self.assertEqual(seen + read_all(s), b"".join(parts))

    def test_large_body_chunked_and_continue(self):
        self.answer(response(b"{}"))
        big = json.dumps(chat("x" * (5 << 20))).encode()
        read_all(self.connect(big))
        self.assertEqual(self.fake.requests[-1][1], big)
        s = self.connect(extra="Transfer-Encoding: chunked\r\nExpect: 100-continue\r\n")
        read_until(s, b"100 Continue\r\n\r\n")
        s.sendall(b"3;x=1\r\nabc\r\n2\r\nde\r\n0\r\nX-T: 1\r\n\r\n")
        read_all(s)
        head, body = self.fake.requests[-1]
        self.assertEqual(body, b"abcde")
        self.assertIn(b"Content-Length: 5\r\n", head)
        self.assertNotIn(b"chunked", head)
        self.assertNotIn(b"Expect", head)

    def test_bad_lengths_and_limit(self):
        for extra, status in (("Content-Length: 1\r\nTransfer-Encoding: chunked\r\n", b"400"),
                              ("Content-Length: -1\r\n", b"400"),
                              ("Content-Length: 1\r\nContent-Length: 2\r\n", b"400"),
                              (f"Content-Length: {(64 << 20) + 1}\r\n", b"413"),
                              ("Transfer-Encoding: chunked\r\n\r\n4000001\r\n", b"413")):
            self.assertEqual(read_all(self.connect(extra=extra)).split()[1], status, extra)
        self.assertEqual(self.fake.requests, [])

    def test_invalid_json_is_forwarded(self):
        self.answer(response(b"{}", "400 Bad Request"))
        self.assertEqual(read_all(self.connect(b"{nope")), response(b"{}", "400 Bad Request"))
        self.assertEqual(self.fake.requests[0][1], b"{nope")
        self.assertEqual(self.live(), [])

    def test_unreachable(self):
        self.start("http://127.0.0.1:1")
        out = read_all(self.connect(chat("q")))
        self.assertIn(b" 503 ", out)
        error = json.loads(out.split(b"\r\n\r\n")[1])["error"]
        self.assertIn("not reachable", error["message"])
        r = self.ended()
        self.assertEqual((r["end"], r["status"], r["lane"]), ("server_error", 503, 0))
        self.assertNotIn(KEY, str(self.log.call_args_list))

    def test_server_drops(self):
        for reply in (SSE_HEAD + sse(delta(content="half")), response(b'{"a":1}')[:-3]):
            self.answer(reply)
            self.assertEqual(read_all(self.connect(chat("q"))), reply)
            self.assertEqual(self.ended()["end"], "server_dropped")
        self.assertEqual(self.log.call_count, 2)

    def test_server_closes_without_a_byte(self):
        self.answer(b"")
        out = read_all(self.connect(chat("q")))
        self.assertTrue(out.startswith(b"HTTP/1.1 503 "), out)
        error = json.loads(out.split(b"\r\n\r\n")[1])["error"]
        self.assertEqual(error, {"message": proxy.UNREACHABLE, "type": "server_error"})
        r = self.ended()
        self.assertEqual((r["end"], r["status"], r["error"]), ("server_dropped", 503, proxy.UNREACHABLE))


class KeepAlive(Base):
    def queued(self, reply):
        release = threading.Event()

        def script(conn, *_):
            release.wait(5)
            for i in range(0, len(reply), 7):  # the head arrives in several reads
                conn.sendall(reply[i:i + 7])
                time.sleep(0.001)

        self.fake.script = script
        return release

    def test_queued_then_data(self):
        body = sse(delta("stop", content="late"), b"[DONE]")
        release = self.queued(SSE_HEAD + body)
        s = self.connect(chat("q"))
        out = read_until(s, b": keep-alive\n\n: keep-alive\n\n")
        self.assertEqual(self.live()[0]["state"], "waiting")
        release.set()
        out += read_all(s)
        self.assertEqual(out.count(b"HTTP/1.1"), 1)
        self.assertTrue(out.endswith(body))
        self.assertEqual(out.split(b"\r\n\r\n", 1)[1].replace(b": keep-alive\n\n", b""), body)
        r = self.ended()
        self.assertEqual((r["end"], r["status"]), ("ok", 200))
        self.assertGreaterEqual(r["keepalives"], 2)

    def test_error_after_keepalive(self):
        error = {"message": TOO_LONG, "type": "invalid_request_error"}
        for path, start in ((proxy.CHAT, b"data: "), (proxy.MESSAGES, b"event: error\ndata: ")):
            release = self.queued(response(json.dumps({"error": error}).encode(), "400 Bad Request"))
            s = self.connect(chat("q"), path)
            out = read_until(s, b": keep-alive\n\n")
            release.set()
            out += read_all(s)
            self.assertTrue(out.startswith(b"HTTP/1.1 200 OK"))
            event = out[out.index(start):]
            data = json.loads(event.split(b"data: ")[1])
            self.assertEqual(data["error"], error)
            self.assertEqual(data.get("type"), "error" if path == proxy.MESSAGES else None)
            self.assertNotIn(b"400", out)
            r = self.ended()
            self.assertEqual((r["end"], r["status"], r["error"]), ("server_error", 400, TOO_LONG))

    def test_server_closes_after_keepalive(self):
        for path, start in ((proxy.CHAT, b"data: "), (proxy.MESSAGES, b"event: error\ndata: ")):
            release = self.queued(b"")
            s = self.connect(chat("q"), path)
            out = read_until(s, b": keep-alive\n\n")
            release.set()
            out += read_all(s)
            self.assertEqual(out.count(b"HTTP/1.1"), 1)
            data = json.loads(out[out.index(start):].split(b"data: ")[1])
            self.assertEqual(data["error"], {"message": proxy.UNREACHABLE, "type": "server_error"})
            self.assertEqual(data.get("type"), "error" if path == proxy.MESSAGES else None)
            r = self.ended()
            self.assertEqual((r["end"], r["error"]), ("server_dropped", proxy.UNREACHABLE))

    def test_early_error_passes_unchanged(self):
        reply = response(json.dumps({"error": {"message": TOO_LONG}}).encode(), "400 Bad Request")
        self.answer(reply)
        self.assertEqual(read_all(self.connect(chat("q"))), reply)

    def test_no_keepalive_without_stream(self):
        def script(conn, *_):
            time.sleep(0.6)
            conn.sendall(response(b"{}"))

        self.fake.script = script
        self.assertEqual(read_all(self.connect(chat("q", stream=False))), response(b"{}"))

    def test_client_leaves(self):
        for before in (b"", SSE_HEAD + sse(delta(content="x"))):
            for wait in (0, 0.5):
                self.fake.closed.clear()

                def script(conn, *_):
                    conn.sendall(before)
                    self.fake.wait_close(conn)

                self.fake.script = script
                s = self.connect(chat("q"))
                time.sleep(wait + 0.05)
                s.close()
                self.assertTrue(self.fake.closed.wait(1))
                self.assertEqual(self.ended()["end"], "client_left")


class CaptureTest(Base):
    def test_openai_stream_split(self):
        data = SSE_HEAD + sse(
            delta(role="assistant", content=""), delta(reasoning_content="thïnk"), delta(content="€\U0001F600"),
            delta(tool_calls=[{"index": 0, "function": {"name": "ls", "arguments": ""}}]),
            delta(tool_calls=[{"index": 0, "function": {"arguments": '{"p":1}'}}]),
            {**delta("tool_calls"), "usage": {"prompt_tokens": 10, "completion_tokens": 4,
                                              "prompt_tokens_details": {"cached_tokens": 6}}}, b"[DONE]")

        def script(conn, *_):
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            for i in range(0, len(data), 3):
                conn.sendall(data[i:i + 3])
                time.sleep(0.0005)

        self.fake.script = script
        self.assertEqual(read_all(self.connect(chat("q"))), data)
        r = self.ended()
        self.assertEqual(r["pieces"], [["think", "thïnk"], ["text", "€\U0001F600"], ["tool", "ls"],
                                       ["tool", '{"p":1}']])
        self.assertEqual(r["usage"], {"prompt": 10, "cached": 6, "completion": 4})
        self.assertEqual((r["finish"], r["end"], r["n_pieces"]), ("tool_calls", "ok", 4))

    def test_anthropic_stream_and_messages(self):
        events = [
            {"type": "message_start", "message": {"usage": {"input_tokens": 3, "cache_read_input_tokens": 7}}},
            {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "hm"}},
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "yes"}},
            {"type": "content_block_start", "content_block": {"type": "tool_use", "name": "ls", "input": {}}},
            {"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": "{}"}},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 5}}]
        body = {"stream": True, "system": [{"type": "text", "text": "sys"}],
                "tools": [{"name": "ls", "description": "list", "input_schema": {}}],
                "messages": [
                    {"role": "user", "content": [{"type": "text", "text": "hi"},
                                                 {"type": "image", "source": {"data": "A" * 4096}}]},
                    {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "ls", "input": {"a": 1}}]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "out"}]},
                    {"role": "assistant", "content": None}]}
        self.run_chat(body, SSE_HEAD + sse(*events), proxy.MESSAGES)
        r = self.ended()
        self.assertEqual(r["pieces"], [["think", "hm"], ["text", "yes"], ["tool", "ls"], ["tool", "{}"]])
        self.assertEqual(r["usage"], {"prompt": 10, "cached": 7, "completion": 5})
        self.assertEqual((r["finish"], r["end"]), ("tool_use", "ok"))
        full = json.loads(self.get(f"/live/{r['id']}")[1])
        self.assertEqual(full["system"], "sys")
        self.assertEqual(full["tools"], [{"name": "ls", "description": "list"}])
        self.assertEqual(full["messages"][0]["text"], "hi\n[image, 3 KB]")
        self.assertEqual(full["messages"][1]["tool_calls"], [{"name": "ls", "arguments": '{"a": 1}'}])
        self.assertEqual((full["messages"][2]["text"], full["messages"][2]["tool_call_id"]), ("out", "t1"))

    def test_non_streamed_and_stream_error(self):
        self.run_chat(chat("q", stream=False), response(json.dumps({"choices": [{"message": {
            "reasoning_content": "r", "content": "c"}, "finish_reason": "length"}], "usage": {
            "prompt_tokens": 2, "completion_tokens": 1}}).encode()))
        r = self.ended()
        self.assertEqual((r["pieces"], r["finish"], r["end"]), ([["think", "r"], ["text", "c"]], "length", "ok"))
        self.assertEqual(r["usage"], {"prompt": 2, "cached": 0, "completion": 1})
        self.run_chat(chat("q"), SSE_HEAD + sse({"error": {"message": "boom"}}))
        self.assertEqual((self.ended()["end"], self.ended()["error"]), ("server_error", "boom"))

    def test_lanes_and_new_from(self):
        def lane(*texts):
            self.run_chat(chat(*texts))
            r = self.ended()
            return r["lane"], r["new_from"]

        self.assertEqual(lane("a"), (0, 0))
        self.assertEqual(lane("b"), (1, 0))
        self.assertEqual(lane("a", "1", "2"), (0, 1))
        self.assertEqual(lane("b", "1", "2"), (1, 1))
        self.assertEqual(lane("a", "1", "2", "3", "4"), (0, 3))
        self.assertEqual(lane("a", "1", "2", "3", "4"), (0, 5))
        self.assertEqual(lane("c"), (1, 0))  # unused for longest
        requests = self.live()
        self.assertEqual([i for i, r in enumerate(requests) if "pieces" in r], [5, 6])

    def test_three_at_once(self):
        gates = {}

        def script(conn, _, body):
            gate = gates[json.loads(body)["messages"][0]["content"]]
            gate.wait(5)
            conn.sendall(SSE_HEAD + sse(delta("stop")))

        self.fake.script = script
        sockets = {}
        for name in "abc":
            gates[name] = threading.Event()
            sockets[name] = self.connect(chat(name))
            while len(self.live()) != len(sockets):
                time.sleep(0.01)
        self.assertEqual([r["lane"] for r in self.live()], [0, 1, None])
        gates["b"].set()
        read_all(sockets["b"])
        self.ended(1)
        self.assertEqual([r["lane"] for r in self.live()], [0, 1, 1])
        for gate in gates.values():
            gate.set()

    def test_limits(self):
        for i in range(22):
            self.run_chat(chat(str(i)))
        self.assertEqual([r["id"] for r in self.live()], list(range(3, 23)))
        self.assertEqual(self.get("/live/2")[0], 404)
        with mock.patch.object(proxy, "TEXT_LIMIT", 3000):
            for _ in range(3):
                self.run_chat(chat("x" * 1000))
        texts = [len(json.loads(self.get(f"/live/{i}")[1])["messages"]) for i in (22, 23, 24, 25)]
        self.assertEqual(texts, [0, 0, 1, 1])

    def test_broken_capture(self):
        reply = SSE_HEAD + sse(delta(content="a"), delta("stop"))
        self.answer(reply)
        for method in ("byte", "head", "body", "done"):
            with mock.patch.object(proxy.Capture, method, side_effect=RuntimeError("x")):
                self.assertEqual(read_all(self.connect(chat("q"))), reply)
        with mock.patch.object(proxy.Store, "add", side_effect=RuntimeError("x")):
            self.assertEqual(read_all(self.connect(chat("q"))), reply)
        bad = SSE_HEAD + sse(b"{not json") + sse({"choices": 5})
        self.answer(bad)
        self.assertEqual(read_all(self.connect(chat("q"))), bad)

    def test_key_and_health(self):
        self.run_chat(chat("q"))
        for path in ("/live", "/live/1"):
            self.assertNotIn(b"secret-key", self.get(path)[1])
        self.assertEqual(self.get("/healthz"), (200, b"ok"))
        self.assertEqual(self.get("/nope")[0], 404)


class OneLane(Base):
    lanes = 1

    def test_one_lane(self):
        for name in "ab":
            self.run_chat(chat(name))
            self.assertEqual(self.ended()["lane"], 0)
        self.assertEqual(json.loads(self.get("/live")[1])["lanes"], 1)


if __name__ == "__main__":
    unittest.main()
