"""Read-only statistics page backend for a RustingStrata server and the GPUs of this machine."""
import collections
import http.client
import http.server
import json
import os
import re
import signal
import stat
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import hardware

PAGE = Path(__file__).with_name("index.html")
CSP = ("default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; "
       "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
TOKENIZE_LIMIT = 200 * 1024
HISTORY = ("t", "decode_tps", "prefill_tps", "gpu_busy", "vram_used", "power_w", "temp_c", "ram_used", "cpu_pct",
           "sclk_mhz", "disk_read_bps", "steal_pct")
RANGES = (60, 300, 1800, 3600, 43200)  # seconds the page can show
POINTS = 300  # per chart


def number(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def call(url, path, timeout, key=None, content=None):
    """(status, body) of a GET, or of a POST when there is content. Raises OSError/HTTPException."""
    u = urllib.parse.urlsplit(url)
    # http.client follows no redirect and no proxy variable, so the key only goes to this URL.
    cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    conn = cls(u.netloc, timeout=timeout)
    try:
        conn.request("GET" if content is None else "POST", u.path.rstrip("/") + path, content,
                     {"Content-Type": "application/json", **({"Authorization": f"Bearer {key}"} if key is not None else {})})
        r = conn.getresponse()
        return r.status, r.read()
    finally:
        conn.close()


def error_body(message):
    return json.dumps({"error": message}).encode()


def read_requests(path):
    """The last 100 requests of the usage log, oldest first; reads at most its last 64 KiB."""
    with open(path, "rb") as f:
        start = max(0, f.seek(0, os.SEEK_END) - 65536)
        f.seek(start)
        lines = f.read(65536).split(b"\n")
    # The last piece is empty or a line still being written; after a seek the first one is cut off.
    requests = []
    for line in lines[1 if start else 0:-1]:
        try:
            r = json.loads(line, parse_constant=lambda _: None)
        except (ValueError, RecursionError):
            continue
        if isinstance(r, dict):
            r.pop("key", None)
            requests.append(r)
    return requests[-100:]


class Monitor:
    def __init__(self, url, key, sysfs="/sys", clock=time.monotonic, usage="/usage/requests.jsonl",
                 proxy="http://proxy:8082", proc="/proc"):
        self.url, self.key, self.sysfs, self.clock, self.usage = url, key, sysfs, clock, usage
        self.proxy = proxy
        self.hardware, self.hw = hardware.Hardware(proc, sysfs, clock), {}
        self.requests, self.requests_for = None, None  # requests_for: (mtime, size) of what was read
        self.history = collections.deque(maxlen=RANGES[-1])  # one row per second, about 15 MB when full
        self.restarts, self.last_restart, self.uptime = 0, None, None
        self.props, self.props_for = None, None
        self.decoding = None  # (live_tokens, clock) of the previous sample, if it was generating
        self.lock = threading.Lock()
        self.publish(time.time(), False, "not polled yet", None, None, None, [])

    def get(self, path):
        """(status, JSON object or None). Raises OSError/HTTPException if the server does not answer."""
        status, body = call(self.url, path, 3, self.key)
        try:
            # NaN and Infinity would make /api/data unreadable for the browser.
            data = json.loads(body, parse_constant=lambda _: None)
        except (ValueError, RecursionError):
            data = None
        return status, data if isinstance(data, dict) else None

    def live(self, path):
        """(status, JSON bytes) for /api/live...: the proxy's answer, passed on unparsed."""
        try:
            # No key: the proxy's internal port needs none.
            status, body = call(self.proxy, path, 3)
        except Exception as e:
            return 502, error_body(f"the proxy is not reachable ({type(e).__name__})")
        if status == 200:
            return status, body
        if status == 404:
            return status, error_body("the proxy no longer keeps this request")
        return 502, error_body(f"the proxy answered HTTP {status}")

    def tokens(self, request, n):
        """(status, JSON bytes) with the tokens of message n of a captured request."""
        status, body = self.live(f"/live/{request}")
        if status != 200:
            return status, body
        try:
            text = json.loads(body)["messages"][n]["text"]
            raw = text.encode(errors="replace")
        except (ValueError, RecursionError, LookupError, TypeError, AttributeError):
            return 404, error_body("no text for this message")
        # "ignore" drops the character the limit cut in half.
        content = raw[:TOKENIZE_LIMIT].decode(errors="ignore")
        try:
            status, body = call(self.url, "/tokenize", 10, self.key,
                                json.dumps({"content": content, "with_pieces": True}).encode())
            tokens = json.loads(body)["tokens"] if status == 200 else None
        except TimeoutError:
            return 504, error_body("the server is busy")
        except (ValueError, RecursionError, LookupError, TypeError):
            tokens = None
        # Only the type name: http.client messages can quote the Authorization header.
        except Exception as e:
            return 502, error_body(f"cannot reach LLM server ({type(e).__name__})")
        if not isinstance(tokens, list):
            return 502, error_body(f"the server could not tokenize the text (HTTP {status})")
        out = {"tokens": tokens, "truncated": len(raw) > TOKENIZE_LIMIT}
        return 200, json.dumps(out, separators=(",", ":")).encode()

    def fetch(self):
        stats = health = slots = None
        try:
            status, body = self.get("/api/stats")
            if status == 401:
                error = "wrong API key: /api/stats answered 401"
            elif status != 200:
                error = f"/api/stats answered HTTP {status}"
            elif body is None or number(body.get("uptime_s")) is None:
                error = "/api/stats sent invalid data"
            else:
                stats, error = body, None
            status, body = self.get("/health")
            if status in (200, 503):
                health = body
            status, body = self.get("/slots")
            if status == 200:
                slots = body
            if stats:
                wanted = [stats.get(k) for k in ("model", "loading", "unloaded")]
                if self.props is None or wanted != self.props_for:
                    status, body = self.get("/props")
                    self.props, self.props_for = body if status == 200 else None, wanted
        except TimeoutError:
            stats, error = None, "LLM server timed out"
        # Only the type name: http.client messages can quote the Authorization header.
        except Exception as e:
            stats, error = None, f"cannot reach LLM server ({type(e).__name__})"
        if not stats:
            self.props = None
        return stats, error, health, slots

    def load_requests(self):
        try:
            st = os.stat(self.usage)
            # Not a regular file: opening a FIFO would block the poll.
            if not stat.S_ISREG(st.st_mode):
                raise OSError("not a file")
            if (st.st_mtime_ns, st.st_size) != self.requests_for:
                self.requests, self.requests_for = read_requests(self.usage), (st.st_mtime_ns, st.st_size)
        except OSError:
            self.requests, self.requests_for = None, None

    def poll(self):
        self.load_requests()
        gpus = hardware.read_gpus(self.sysfs)
        self.hw = self.hardware.read()
        stats, error, health, slots = self.fetch()
        now, clock = time.time(), self.clock()
        decode = prefill = None
        system, decoding = {}, None
        if stats:
            uptime = stats["uptime_s"]
            if self.uptime is not None and uptime < self.uptime:
                self.restarts += 1
                self.last_restart = now - uptime
                self.decoding = None
            self.uptime = uptime
            if isinstance(stats.get("system"), dict):
                system = stats["system"]
            tokens = number(stats.get("live_tokens"))
            if stats.get("state") == "generating" and tokens is not None:
                decoding = (tokens, clock)
                if self.decoding and tokens >= self.decoding[0] and clock > self.decoding[1]:
                    decode = (tokens - self.decoding[0]) / (clock - self.decoding[1])
            elif stats.get("state") == "reading":
                prefill = number(stats.get("live_prefill_tok_s"))
        self.decoding = decoding
        gpu = max(gpus, key=lambda g: g["vram_total"] if "vram_total" in g else 0, default={})
        self.history.append((now, decode, prefill, gpu.get("busy_pct"), gpu.get("vram_used"), gpu.get("power_w"),
                             gpu.get("temps", {}).get("edge"), number(system.get("ram_used")),
                             number(system.get("cpu_pct")), gpu.get("sclk_mhz"),
                             sum(d["read_bps"] for d in self.hw["disks"]) if "disks" in self.hw else None,
                             self.hw.get("cpu", {}).get("steal_pct")))
        self.publish(now, stats is not None, error, stats, health, slots, gpus)

    def series(self, seconds):
        """The history of the last `seconds`: mean values of at most POINTS steps, and the real maximum of each series."""
        rows = list(self.history)  # one step for the interpreter, so the polling thread cannot interfere
        width = max(1, seconds // POINTS)
        now = time.time()
        first = next((i for i, row in enumerate(rows) if row[0] >= now - seconds), len(rows))
        rows, steps = rows[first:], {}
        for row in rows:
            # Steps at fixed times: a shown value does not change when the window moves on.
            steps.setdefault(row[0] // width, []).append(row)

        def mean(values):
            return sum(values) / len(values) if values else None

        out = {"range": seconds, "now": now, "max": {}}
        for i, name in enumerate(HISTORY):
            out[name] = [mean([row[i] for row in step if row[i] is not None]) for step in steps.values()]
            out["max"][name] = max((row[i] for row in rows if row[i] is not None), default=None)
        return json.dumps(out, separators=(",", ":")).encode()

    def publish(self, now, online, error, stats, health, slots, gpus):
        recent = list(self.history)[-60:]
        body = json.dumps({
            "now": now, "online": online, "error": error,
            "restarts": self.restarts, "last_restart": self.last_restart,
            "stats": stats, "health": health, "slots": slots, "props": self.props, "gpus": gpus,
            "hw": self.hw,
            "requests": self.requests,
            "history": {name: [row[i] for row in recent] for i, name in enumerate(HISTORY)},  # the last minute
        }, separators=(",", ":")).encode()
        with self.lock:
            self.body = body

    def data(self):
        with self.lock:
            return self.body

    def run(self):
        while True:
            start = time.monotonic()
            try:
                self.poll()
            except Exception as e:
                print(f"poll failed: {type(e).__name__}", file=sys.stderr, flush=True)
            time.sleep(max(0, 1 - (time.monotonic() - start)))


class Handler(http.server.BaseHTTPRequestHandler):
    timeout = 10

    def do_GET(self):
        # Only plain integers reach the proxy's path.
        live = re.fullmatch(r"/api/live(/[0-9]{1,15})?", self.path)
        history = re.fullmatch(r"/api/history/([0-9]{1,5})", self.path)
        tokens = re.fullmatch(r"/api/tokens/([0-9]{1,15})/([0-9]{1,15})", self.path)
        if live:
            status, body = self.server.monitor.live("/live" + (live[1] or ""))
            self.reply(status, "application/json", body)
        elif tokens:
            status, body = self.server.monitor.tokens(int(tokens[1]), int(tokens[2]))
            self.reply(status, "application/json", body)
        elif history and int(history[1]) in RANGES:
            self.reply(200, "application/json", self.server.monitor.series(int(history[1])))
        elif self.path == "/api/data":
            self.reply(200, "application/json", self.server.monitor.data())
        elif self.path == "/healthz":
            self.reply(200, "text/plain", b"ok")
        elif self.path == "/" and PAGE.is_file():
            self.reply(200, "text/html; charset=utf-8", PAGE.read_bytes(),
                       {"X-Content-Type-Options": "nosniff", "Content-Security-Policy": CSP})
        else:
            self.not_found()

    def not_found(self):
        self.reply(404, "text/plain", b"not found")

    do_HEAD = do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = not_found

    def reply(self, status, ctype, body, headers={}):
        self.send_response(status)
        for k, v in {"Content-Type": ctype, "Content-Length": len(body), "Cache-Control": "no-store", **headers}.items():
            self.send_header(k, str(v))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def log_message(self, *args):
        pass


class Server(http.server.ThreadingHTTPServer):
    def __init__(self, address, monitor):
        self.monitor = monitor
        super().__init__(address, Handler)

    def handle_error(self, request, client_address):
        if not isinstance(sys.exception(), (ConnectionError, TimeoutError)):
            super().handle_error(request, client_address)


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    monitor = Monitor(os.environ.get("LLM_URL") or "http://llm:8080", os.environ.get("API_KEY") or "local",
                      proxy=os.environ.get("PROXY_URL") or "http://proxy:8082")
    server = Server(("0.0.0.0", 8081), monitor)
    threading.Thread(target=monitor.run, daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
