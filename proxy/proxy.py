"""Live proxy in front of the LLM server: passes every byte on unchanged, and captures chat requests for the monitor."""
import collections
import hashlib
import http.server
import json
import os
import re
import selectors
import signal
import socket
import sys
import threading
import time
import urllib.parse

CHAT = "/v1/chat/completions"
MESSAGES = "/v1/messages"
BODY_LIMIT = 64 << 20
TEXT_LIMIT = 64 << 20  # stored request bodies, all captured requests together
HOP = {"connection", "keep-alive", "proxy-connection", "proxy-authenticate", "proxy-authorization", "te", "trailer",
       "transfer-encoding", "upgrade", "expect", "content-length"}
UNREACHABLE = "server_error: the LLM server is not reachable (it may be starting or loading the model)"


def log(text):
    print(text, file=sys.stderr, flush=True)


def obj(v):
    return v if isinstance(v, dict) else {}


def items(v):
    return v if isinstance(v, list) else []


def image(data):
    return f"[image, {len(data) * 3 // 4 // 1024} KB]" if isinstance(data, str) else "[image]"


def text_of(content):
    if isinstance(content, str):
        return content
    parts = []
    for p in items(content):
        p = {"type": "text", "text": p} if isinstance(p, str) else obj(p)
        kind = p.get("type")
        if kind == "text":
            parts.append(str(p.get("text") or ""))
        elif kind == "image":
            parts.append(image(obj(p.get("source")).get("data")))
        elif kind == "image_url":
            url = obj(p.get("image_url")).get("url")
            data = url.partition(",")[2] if isinstance(url, str) and url.startswith("data:") else None
            parts.append(image(data))
        elif kind == "tool_result":
            parts.append(text_of(p.get("content")))
    return "\n".join(parts)


def message(m):
    m = obj(m)
    calls = [obj(obj(c).get("function")) for c in items(m.get("tool_calls"))]
    calls = [{"name": f.get("name"), "arguments": f.get("arguments")} for f in calls]
    call_id = m.get("tool_call_id")
    for p in map(obj, items(m.get("content"))):
        if p.get("type") == "tool_use":
            calls.append({"name": p.get("name"), "arguments": json.dumps(p.get("input"))})
        elif p.get("type") == "tool_result" and call_id is None:
            call_id = p.get("tool_use_id")
    return {"role": m.get("role"), "text": text_of(m.get("content")), "tool_calls": calls, "tool_call_id": call_id}


class Store:
    """The captured requests and the lanes. The lock is never held during I/O or while texts are serialized."""

    def __init__(self, lanes):
        self.lock = threading.Lock()
        self.lanes = [{"conversation": None, "busy": None, "used": 0} for _ in range(lanes)]
        self.requests = collections.deque(maxlen=20)
        self.previous = collections.OrderedDict()  # conversation -> message hashes of its latest request
        self.waiting = []  # running requests without a lane
        self.next_id = self.tick = 0
        self.run = os.urandom(4).hex()  # tells the tags of this start from earlier ones

    def add(self, path, body, size):
        system = text_of(body["system"]) if path == MESSAGES and body.get("system") is not None else None
        messages = [message(m) for m in body["messages"]]
        tools = [obj(obj(t).get("function") or t) for t in items(body.get("tools"))]
        tools = [{"name": t.get("name"), "description": t.get("description")} for t in tools]
        dumps = [json.dumps(m) for m in messages]
        first_user = next((i for i, m in enumerate(messages) if m["role"] == "user"), len(messages))
        conversation = hashlib.sha256(json.dumps([system, dumps[:first_user + 1]]).encode()).hexdigest()[:8]
        hashes = [hash(d) for d in dumps]
        r = {"id": 0, "tag": None, "lane": None, "conversation": conversation, "path": path, "model": body.get("model"),
             "stream": body.get("stream") is True, "started": time.time(), "first_byte": None, "first_token": None,
             "ended": None, "state": "waiting", "end": None, "status": None, "error": None, "finish": None,
             "body_bytes": size, "n_messages": len(messages), "new_from": 0, "n_tools": len(tools),
             "keepalives": 0, "n_pieces": 0, "usage": None,
             "_pieces": [], "_texts": {"messages": messages, "system": system, "tools": tools}}
        with self.lock:
            self.next_id += 1
            r["id"] = self.next_id
            r["tag"] = f"{self.run}-{self.next_id}"
            old = self.previous.pop(conversation, [])
            r["new_from"] = next((i for i, (a, b) in enumerate(zip(old, hashes)) if a != b), min(len(old), len(hashes)))
            self.previous[conversation] = hashes
            if len(self.previous) > 40:
                self.previous.popitem(last=False)
            free = [i for i, lane in enumerate(self.lanes) if lane["busy"] is None]
            if free:
                same = [i for i in free if self.lanes[i]["conversation"] == conversation]
                self.take(same[0] if same else min(free, key=lambda i: self.lanes[i]["used"]), r)
            else:
                self.waiting.append(r)
            self.requests.append(r)
            total = 0
            for other in reversed(self.requests):
                if other["_texts"]:
                    total += other["body_bytes"]
                    if total > TEXT_LIMIT:
                        other["_texts"] = None
        return r

    def take(self, i, r):
        r["lane"] = i
        self.lanes[i].update(busy=r, conversation=r["conversation"])

    def release(self, r):
        with self.lock:
            if r in self.waiting:
                self.waiting.remove(r)
            i = r["lane"]
            if i is None or self.lanes[i]["busy"] is not r:
                return
            self.tick += 1
            self.lanes[i].update(busy=None, used=self.tick)
            if self.waiting:
                same = (w for w in self.waiting if w["conversation"] == r["conversation"])
                following = next(same, self.waiting[0])
                self.waiting.remove(following)
                self.take(i, following)

    @staticmethod
    def public(r):
        return {k: v for k, v in r.items() if not k.startswith("_")}

    def live(self):
        with self.lock:
            newest = {r["lane"]: r["id"] for r in self.requests if r["lane"] is not None}
            out = []
            for r in self.requests:
                d = self.public(r)
                if r["ended"] is None or r["id"] in newest.values():
                    d["pieces"] = r["_pieces"][-4000:]
                out.append(d)
        return {"now": time.time(), "lanes": len(self.lanes), "requests": out}

    def one(self, rid):
        with self.lock:
            r = next((r for r in self.requests if r["id"] == rid), None)
            if r is None:
                return None
            d, pieces, texts = self.public(r), r["_pieces"][:], r["_texts"]
        return {**d, "pieces": pieces, **(texts or {"messages": [], "system": None, "tools": []})}


class Capture:
    """Follows one reply. Its methods may raise: the caller goes through Handler.capture()."""

    def __init__(self, store, record):
        self.store, self.record = store, record
        self.anthropic = record["path"] == MESSAGES
        self.sse, self.broken, self.complete = False, False, False
        self.buffer, self.usage = bytearray(), {}

    def set(self, **values):
        with self.store.lock:
            self.record.update(values)

    def byte(self):
        if self.record["first_byte"] is None:
            self.set(first_byte=time.time())

    def head(self, status, sse):
        self.sse = sse
        self.set(status=status, state="reading")

    def body(self, data):
        self.buffer += data
        if not self.sse:
            if len(self.buffer) > BODY_LIMIT:
                raise OverflowError
        elif b"\n" in data:
            *lines, self.buffer = self.buffer.split(b"\n")
            for line in lines:
                if line.startswith(b"data:"):
                    text = line[5:].strip()
                    if text != b"[DONE]":
                        self.event(obj(json.loads(text.decode("utf-8", "replace"))))

    def piece(self, kind, text):
        if not isinstance(text, str) or not text:
            return
        with self.store.lock:
            r = self.record
            if r["first_token"] is None:
                r.update(first_token=time.time(), state="generating")
            r["_pieces"].append((kind, text))
            r["n_pieces"] += 1

    def error(self, error):
        text = obj(error).get("message") if isinstance(error, dict) else error
        self.set(error=str(text)[:2000])

    def count(self, usage):
        if not isinstance(usage, dict):
            return
        self.usage.update(usage)
        u = self.usage
        if self.anthropic:
            cached = u.get("cache_read_input_tokens") or 0
            prompt = (u.get("input_tokens") or 0) + cached + (u.get("cache_creation_input_tokens") or 0)
            completion = u.get("output_tokens")
        else:
            cached = obj(u.get("prompt_tokens_details")).get("cached_tokens") or 0
            prompt, completion = u.get("prompt_tokens"), u.get("completion_tokens")
        self.set(usage={"prompt": prompt, "cached": cached, "completion": completion})

    def finish(self, reason):
        if reason:
            self.complete = True
            self.set(finish=reason)

    def event(self, e):
        """One SSE data object."""
        if e.get("error") is not None:
            self.error(e["error"])
        if not self.anthropic:
            for choice in map(obj, items(e.get("choices"))[:1]):
                self.reply(obj(choice.get("delta")))
                self.finish(choice.get("finish_reason"))
            self.count(e.get("usage"))
            return
        kind, delta = e.get("type"), obj(e.get("delta"))
        if kind == "content_block_start":
            block = obj(e.get("content_block"))
            if block.get("type") == "tool_use":
                self.piece("tool", block.get("name"))
        elif kind == "content_block_delta":
            self.piece("think", delta.get("thinking"))
            self.piece("text", delta.get("text"))
            self.piece("tool", delta.get("partial_json"))
        elif kind == "message_start":
            self.count(obj(e.get("message")).get("usage"))
        elif kind == "message_delta":
            self.count(e.get("usage"))
            self.finish(delta.get("stop_reason"))

    def reply(self, m):
        """An OpenAI delta or message."""
        self.piece("think", m.get("reasoning_content"))
        self.piece("text", m.get("content"))
        for call in map(obj, items(m.get("tool_calls"))):
            f = obj(call.get("function"))
            self.piece("tool", f.get("name"))
            self.piece("tool", f.get("arguments"))

    def whole(self):
        """A reply that is not a stream."""
        data = obj(json.loads(self.buffer))
        self.complete = True
        if data.get("error") is not None:
            self.error(data["error"])
        if self.anthropic:
            for b in map(obj, items(data.get("content"))):
                self.piece("think", b.get("thinking"))
                self.piece("text", b.get("text"))
                if b.get("type") == "tool_use":
                    self.piece("tool", b.get("name"))
                    self.piece("tool", json.dumps(b.get("input")))
            self.finish(data.get("stop_reason"))
        else:
            for choice in map(obj, items(data.get("choices"))[:1]):
                self.reply(obj(choice.get("message")))
                self.finish(choice.get("finish_reason"))
        self.count(data.get("usage"))

    def done(self, client_left, dropped):
        try:
            if not (self.sse or client_left or dropped or self.broken):
                self.whole()
        except Exception:
            self.broken = True  # not the server's fault
            raise
        finally:
            status = self.record["status"]
            if dropped and self.record["first_byte"] is None:
                end = "server_dropped"
            elif self.record["error"] is not None or (status or 0) >= 400:
                end = "server_error"
            elif self.complete:
                end = "ok"
            elif client_left:
                end = "client_left"
            elif dropped or not self.broken:
                end = "server_dropped"
            else:
                end = "ok"
            self.set(end=end, state="done", ended=time.time())
            self.store.release(self.record)


class BadRequest(Exception):
    def __init__(self, status, text):
        self.status, self.text = status, text


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    timeout = 60  # reading the request

    def __getattr__(self, name):
        if name.startswith("do_"):
            return self.forward
        raise AttributeError(name)

    def log_message(self, *args):
        pass

    def reply(self, status, body, ctype="application/json"):
        self.close_connection = True
        self.send_response(status)
        for k, v in (("Content-Type", ctype), ("Content-Length", len(body)), ("Cache-Control", "no-store"),
                     ("Connection", "close")):
            self.send_header(k, str(v))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def fail(self, status, text, kind):
        self.reply(status, json.dumps({"error": {"message": text, "type": kind}}).encode())

    def read_body(self):
        """The request body; None when the request has none."""
        lengths = self.headers.get_all("Content-Length") or []
        encodings = self.headers.get_all("Transfer-Encoding") or []
        too_large = BadRequest(413, "request body is larger than 64 MiB")
        if encodings:
            if lengths or [e.strip().lower() for e in encodings] != ["chunked"]:
                raise BadRequest(400, "bad Transfer-Encoding")
            body = bytearray()
            while True:
                line = self.rfile.readline(1024).split(b";")[0].strip()
                if not re.fullmatch(rb"[0-9a-fA-F]{1,12}", line):
                    raise BadRequest(400, "bad chunk size")
                n = int(line, 16)
                if not n:
                    break
                if n > BODY_LIMIT - len(body):
                    raise too_large
                part = self.rfile.read(n)
                if len(part) != n or self.rfile.readline(3) not in (b"\r\n", b"\n"):
                    raise BadRequest(400, "bad chunk")
                body += part
            for _ in range(100):  # trailers
                if self.rfile.readline(8192) in (b"\r\n", b"\n", b""):
                    return bytes(body)
            raise BadRequest(400, "too many trailers")
        if not lengths:
            return None
        value = lengths[0].strip()
        if len({v.strip() for v in lengths}) != 1 or not re.fullmatch(r"[0-9]{1,18}", value):
            raise BadRequest(400, "bad Content-Length")
        if int(value) > BODY_LIMIT:
            raise too_large
        body = self.rfile.read(int(value))
        if len(body) != int(value):
            raise ConnectionAbortedError
        return body

    def drain(self):
        """Closing with unread input resets the connection, and the client would lose the error reply."""
        self.connection.shutdown(socket.SHUT_WR)
        self.connection.settimeout(2)
        end = time.monotonic() + 10
        while time.monotonic() < end and self.connection.recv(65536):
            pass

    def capture(self, method, *args):
        """Calls a method of the current Capture; nothing it raises reaches the forwarding."""
        c = self.captured
        if c is None or (c.broken and method != "done"):
            return
        try:
            getattr(c, method)(*args)
        except Exception as e:
            c.broken = True
            log(f"capture failed: {type(e).__name__}")

    def forward(self):
        self.close_connection = True
        self.captured = None
        try:
            body = self.read_body()
        except BadRequest as e:
            self.fail(e.status, e.text, "invalid_request_error")
            self.drain()
            return
        # self.path has leading slashes collapsed; the request line has the target as it was sent.
        target = self.requestline.split()[1]
        path = target.split("?")[0]
        stream = False
        if self.command == "POST" and path in (CHAT, MESSAGES) and body:
            try:
                data = json.loads(body)
                stream = isinstance(data, dict) and data.get("stream") is True
                if isinstance(data, dict) and isinstance(data.get("messages"), list):
                    self.captured = Capture(self.server.store, self.server.store.add(path, data, len(body)))
            except Exception as e:
                log(f"capture failed: {type(e).__name__}")
            data = None

        drop = HOP | {t.strip().lower() for v in self.headers.get_all("Connection") or [] for t in v.split(",")}
        head = [f"{self.command} {self.server.prefix}{target} HTTP/1.1"]
        if self.captured:
            drop.add("x-request-tag")
        head += [f"{k}: {v}" for k, v in self.headers.items() if k.lower() not in drop]
        if self.captured:
            head.append(f"X-Request-Tag: {self.captured.record['tag']}")
        if body is not None:
            head.append(f"Content-Length: {len(body)}")
        head += ["Connection: close", "", ""]
        request = "\r\n".join(head).encode("latin-1") + (body or b"")
        del body

        try:
            upstream = socket.create_connection(self.server.upstream, timeout=5)
        except OSError as e:
            log(f"server not reachable ({type(e).__name__})")
            self.capture("head", 503, False)
            self.capture("error", UNREACHABLE)
            self.capture("done", False, False)
            self.fail(503, UNREACHABLE, "server_error")
            return
        client_left, dropped = True, False
        try:
            upstream.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            upstream.setblocking(False)
            self.connection.settimeout(30)  # writing to the client
            client_left, dropped = self.relay(upstream, memoryview(request), stream)
        except (ConnectionError, TimeoutError):
            pass  # writing to the client failed: errors of the server socket are handled in relay()
        finally:
            upstream.close()
            self.capture("done", client_left, dropped)
            r = self.captured and self.captured.record
            if dropped or (r and r["end"] == "server_dropped"):
                log("server dropped the connection before the reply was complete")

    def relay(self, upstream, request, stream):
        """Passes the reply on until one side closes. Returns (client_left, server_dropped)."""
        send = self.connection.sendall
        head = bytearray()  # the server's response head, until it is complete
        status, length, received = None, None, 0
        keeping = False  # the proxy has sent its own head
        error_body = None
        deadline = time.monotonic() + self.server.silence if stream else None
        with selectors.DefaultSelector() as selector:
            selector.register(upstream, selectors.EVENT_READ | selectors.EVENT_WRITE)
            selector.register(self.connection, selectors.EVENT_READ)
            while True:
                wait = None if deadline is None else max(0, deadline - time.monotonic())
                for key, events in selector.select(wait):
                    if key.fileobj is self.connection:
                        try:
                            if not self.connection.recv(65536):
                                return True, False
                        except OSError:
                            return True, False
                        continue
                    if events & selectors.EVENT_WRITE:
                        try:
                            request = request[upstream.send(request):]
                        except BlockingIOError:
                            pass
                        except OSError:
                            request = request[:0]  # the server answered early and closed: read its answer
                        if not request:
                            selector.modify(upstream, selectors.EVENT_READ)
                    if not events & selectors.EVENT_READ:
                        continue
                    try:
                        data = upstream.recv(65536)
                    except BlockingIOError:
                        continue
                    except OSError:
                        data = b""
                    if not data:
                        if head == b"":  # not one byte from the server
                            error = {"message": UNREACHABLE, "type": "server_error"}
                            reply = json.dumps({"error": error}).encode()
                            if keeping:
                                self.send_error_event(503, reply)
                            else:
                                self.capture("head", 503, False)
                                self.capture("error", error)
                                self.reply(503, reply)
                            return False, True
                        if error_body is not None:
                            self.send_error_event(status, error_body)
                            return False, False
                        head_only = self.command == "HEAD" or status in (204, 304)
                        return False, head is not None or (not head_only and length is not None and received < length)
                    if not keeping:
                        send(data)
                        deadline = None
                    self.capture("byte")
                    if head is not None:
                        head += data
                        end = head.find(b"\r\n\r\n")
                        if end < 0:
                            continue
                        top, data, head = bytes(head[:end]).lower(), bytes(head[end + 4:]), None
                        m = re.match(rb"http/\S+ (\d{3})", top)
                        status = int(m[1]) if m else 502
                        m = re.search(rb"\r\ncontent-length:[ \t]*(\d{1,18})", top)
                        length = int(m[1]) if m else None
                        self.capture("head", status, b"text/event-stream" in top)
                        if keeping:
                            deadline = None
                            if status >= 300:
                                error_body = bytearray()
                    received += len(data)
                    if error_body is not None:
                        error_body += data[:65536 - len(error_body)]
                    elif data:
                        if keeping:
                            send(data)
                        self.capture("body", data)
                    if length is not None and received >= length:
                        if error_body is not None:
                            self.send_error_event(status, error_body)
                        return False, False
                if deadline is not None and time.monotonic() >= deadline:
                    if not keeping:
                        keeping = True
                        send(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-store\r\n"
                             b"Connection: close\r\n\r\n")
                    send(b": keep-alive\n\n")
                    deadline = time.monotonic() + self.server.interval
                    if self.captured:
                        with self.server.store.lock:
                            self.captured.record["keepalives"] += 1

    def send_error_event(self, status, body):
        """The server's error, as an event of the stream the proxy has already started."""
        try:
            error = json.loads(body)["error"]
            if not isinstance(error, dict):
                error = {"message": str(error), "type": "server_error"}
        except Exception:
            error = {"message": body.decode("utf-8", "replace") or f"HTTP {status}", "type": "server_error"}
        if self.requestline.split()[1].split("?")[0] == MESSAGES:
            event = f"event: error\ndata: {json.dumps({'type': 'error', 'error': error})}\n\n"
        else:
            event = f"data: {json.dumps({'error': error})}\n\n"
        self.capture("error", error)
        self.connection.sendall(event.encode())


class LiveHandler(Handler):
    """The internal port: read-only views of the store."""
    timeout = 10

    def __getattr__(self, name):
        raise AttributeError(name)

    def do_GET(self):
        m = re.fullmatch(r"/live/([0-9]{1,18})", self.path)
        data = self.server.store.live() if self.path == "/live" else m and self.server.store.one(int(m[1]))
        if self.path == "/healthz":
            self.reply(200, b"ok", "text/plain")
        elif data:
            self.reply(200, json.dumps(data, separators=(",", ":")).encode())
        else:
            self.reply(404, b'{"error":"not found"}')


class Server(http.server.ThreadingHTTPServer):
    request_queue_size = 128

    def handle_error(self, request, client_address):
        e = sys.exception()
        if not isinstance(e, (ConnectionError, TimeoutError)):
            log(f"request failed: {type(e).__name__}")


def make_servers(llm_url, lanes, address=("0.0.0.0", 8080), live_address=("0.0.0.0", 8082), silence=10, interval=15):
    url = urllib.parse.urlsplit(llm_url)
    if url.scheme != "http" or not url.hostname:
        raise SystemExit("LLM_URL must be http://host[:port]")
    public, live = Server(address, Handler), Server(live_address, LiveHandler)
    public.upstream, public.prefix = (url.hostname, url.port or 80), url.path.rstrip("/")
    public.silence, public.interval = silence, interval
    public.store = live.store = Store(lanes)
    return public, live


def main():
    two = os.environ.get("TWO_AGENT_SYSTEM") or "false"
    if two not in ("true", "false"):
        raise SystemExit("TWO_AGENT_SYSTEM must be true or false")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    public, live = make_servers(os.environ.get("LLM_URL") or "http://llm:8080", 2 if two == "true" else 1)
    threading.Thread(target=live.serve_forever, daemon=True).start()
    public.serve_forever()


if __name__ == "__main__":
    main()
