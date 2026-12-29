import http.client
import http.server
import json
import shutil
import socket
import struct
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path

import hardware
import server

KEY = "secret-key-123"


class FakeLLM(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.seen.append((self.path, self.headers["Authorization"]))
        status, body = self.server.routes[self.path]
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        content = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.posted.append(content)
        time.sleep(self.server.delay)
        if self.headers["Content-Type"] != "application/json":  # as Strata does
            self.send_error(415)
            return
        self.do_GET()

    def log_message(self, *args):
        pass


def serve(srv):
    threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
    return srv


def stats(uptime=100, state="idle", tokens=0, **extra):
    return {"model": "m", "loading": False, "unloaded": False, "state": state, "live_tokens": tokens,
            "live_prefill_tok_s": 500.0, "uptime_s": uptime, "system": {"ram_used": 7, "cpu_pct": 3.5}, **extra}


def write(root, name, value):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{value}\n")


class MonitorTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sys = Path(tmp.name)
        dev = self.sys / "class/drm/card1/device"
        for name, value in {"mem_info_vram_total": 1000, "mem_info_vram_used": 400, "gpu_busy_percent": 55,
                            "hwmon/hwmon3/power1_input": 90_000_000, "hwmon/hwmon3/temp1_input": 42000,
                            "hwmon/hwmon3/temp1_label": "edge", "hwmon/hwmon3/freq1_input": 2_000_000_000}.items():
            write(dev, name, value)
        write(self.sys, "class/drm/card0/device/vendor", "0x1234")  # no VRAM: skipped
        write(self.sys, "class/drm/card1-DP-1/device/mem_info_vram_total", 5)  # connector: skipped

        self.llm = serve(http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeLLM))
        self.addCleanup(self.llm.server_close)
        self.addCleanup(self.llm.shutdown)
        self.llm.seen, self.llm.posted, self.llm.delay = [], [], 0
        self.llm.routes = {"/api/stats": (200, stats()), "/health": (200, {"status": "ok"}),
                           "/slots": (200, {"slots": [], "n_slots": 0}), "/props": (200, {"model_alias": "m"})}
        self.url = f"http://127.0.0.1:{self.llm.server_port}"
        self.time = 0.0
        self.usage = self.sys / "requests.jsonl"
        self.monitor = server.Monitor(self.url, KEY, self.sys, clock=lambda: self.time, usage=self.usage)

    def poll(self, answer=None, step=1.0):
        if answer:
            self.llm.routes["/api/stats"] = (200, answer)
        self.time += step
        self.monitor.poll()
        self.assertNotIn(KEY.encode(), self.monitor.data())
        data = json.loads(self.monitor.data())
        self.assertEqual(len({len(v) for v in data["history"].values()}), 1)
        return data

    def test_normal_and_missing_gpu_fields(self):
        data = self.poll()
        self.assertTrue(data["online"])
        self.assertIsNone(data["error"])
        self.assertEqual(data["props"], {"model_alias": "m"})
        self.assertEqual(data["slots"]["n_slots"], 0)
        self.assertEqual(data["gpus"], [{"card": "card1", "busy_pct": 55, "vram_used": 400, "vram_total": 1000,
                                         "power_w": 90.0, "sclk_mhz": 2000.0, "temps": {"edge": 42.0}}])
        h = data["history"]
        self.assertEqual((h["temp_c"], h["ram_used"], h["cpu_pct"]), ([42.0], [7], [3.5]))
        self.assertEqual({a for _, a in self.llm.seen}, {f"Bearer {KEY}"})
        self.poll()
        self.assertEqual([p for p, _ in self.llm.seen].count("/props"), 1)
        self.poll(stats(model="other"))
        self.assertEqual([p for p, _ in self.llm.seen].count("/props"), 2)

    def test_loading(self):
        self.llm.routes["/health"] = (503, {"status": "loading"})
        self.llm.routes["/slots"] = (503, {"error": {}})
        data = self.poll()
        self.assertEqual((data["online"], data["health"], data["slots"]), (True, {"status": "loading"}, None))

    def test_wrong_key(self):
        self.llm.routes["/api/stats"] = self.llm.routes["/slots"] = self.llm.routes["/props"] = (401, {})
        data = self.poll()
        self.assertFalse(data["online"])
        self.assertIn("wrong API key", data["error"])

    def test_broken_json(self):
        for body in (b"{nope", b"[1]", b"{}"):
            self.llm.routes["/api/stats"] = (200, body)
            data = self.poll()
            self.assertEqual((data["online"], data["stats"]), (False, None))
            self.assertIn("invalid", data["error"])

    def test_offline_then_restart_counted_once(self):
        self.poll(stats(uptime=500))
        with socket.socket() as s:  # bound, not listening: refused
            s.bind(("127.0.0.1", 0))
            self.monitor.url = f"http://127.0.0.1:{s.getsockname()[1]}"
            data = self.poll()
        self.assertEqual((data["online"], data["health"], data["props"], data["restarts"]), (False, None, None, 0))
        self.assertTrue(data["error"])
        self.assertEqual(data["history"]["gpu_busy"], [55, 55])
        self.monitor.url = self.url
        data = self.poll(stats(uptime=5))
        self.assertEqual(data["restarts"], 1)
        self.assertAlmostEqual(data["last_restart"], data["now"] - 5)
        self.assertEqual(data["props"], {"model_alias": "m"})
        self.assertEqual(self.poll(stats(uptime=6))["restarts"], 1)

    def test_rates(self):
        self.poll(stats(state="reading"))
        self.poll(stats(state="generating", tokens=10))
        self.poll(stats(state="generating", tokens=70), step=2.0)
        self.poll(stats(state="generating", tokens=5))
        self.poll(stats(state="generating", tokens=25))
        h = self.poll(stats())["history"]
        self.assertEqual(h["decode_tps"], [None, None, 30.0, None, 20.0, None])
        self.assertEqual(h["prefill_tps"], [500.0, None, None, None, None, None])

    def test_requests_cut_error_and_half_line(self):
        self.assertIsNone(self.poll()["requests"])  # no file yet
        lines = [{"at": i, "finish": f, "key": "admin"} for i, f in enumerate(("cut", "error"))]
        new = {"id": 3, "tag": "0a1b2c3d-4", "slot": 0, "queue_ms": 1.5, "read_tokens": 9, "reuse": "parked",
               "experts": [1, 2], "drafts": None}
        lines[0].update(new)
        self.usage.write_text("".join(json.dumps(x) + "\n" for x in lines) + 'broken\n[1]\n{"at": 2, "fin')
        data = self.poll()
        self.assertEqual(data["requests"], [{"at": 0, "finish": "cut", **new}, {"at": 1, "finish": "error"}])
        with self.usage.open("a") as f:
            f.write('ish": "stop"}\n')
        self.llm.routes["/api/stats"] = (500, {})
        data = self.poll()
        self.assertEqual((data["online"], [r["finish"] for r in data["requests"]]), (False, ["cut", "error", "stop"]))
        self.usage.unlink()
        self.assertIsNone(self.poll()["requests"])
        self.usage.mkdir()  # unreadable as a file
        self.assertIsNone(self.poll()["requests"])

    def test_requests_big_file(self):
        self.usage.write_text("".join(json.dumps({"at": i, "key": "admin", "pad": "x" * 200}) + "\n" for i in range(1000)))
        self.assertGreater(self.usage.stat().st_size, 65536)
        self.assertEqual([r["at"] for r in self.poll()["requests"]], list(range(900, 1000)))
        self.usage.write_text("".join(json.dumps({"at": i, "pad": "x" * 2000}) + "\n" for i in range(100)))
        at = [r["at"] for r in self.poll()["requests"]]
        self.assertEqual(at, list(range(100 - len(at), 100)))  # only whole lines of the last 64 KiB
        self.assertTrue(30 <= len(at) <= 32, len(at))

    def test_history_ranges(self):
        now = time.time()
        self.monitor.history.extend((now - 7200 + i, None if i % 2 else i, *[float(i % 100)] * 10) for i in range(7200))
        for seconds, width in ((60, 1), (300, 1), (1800, 6), (3600, 12), (43200, 144)):
            data = json.loads(self.monitor.series(seconds))
            t = data["t"]
            self.assertEqual({len(data[name]) for name in server.HISTORY}, {len(t)})
            self.assertLessEqual(len(t), server.POINTS + 1)
            self.assertAlmostEqual(len(t), min(seconds, 7200) / width, delta=1)
            self.assertGreaterEqual(t[0], now - seconds - 1)
            self.assertEqual((t, data["max"]["cpu_pct"]), (sorted(t), 99.0))  # the mean of a step hides the peak
        self.assertEqual(data["max"]["decode_tps"], 7198)
        self.assertIsNotNone(data["decode_tps"][3])  # gaps inside a step do not count as zero
        self.assertEqual(len(self.poll()["history"]["t"]), 60)
        self.monitor.history.clear()
        self.assertEqual((json.loads(self.monitor.series(60))["t"], json.loads(self.monitor.series(60))["max"]["cpu_pct"]), ([], None))

    def test_routes(self):
        web = serve(server.Server(("127.0.0.1", 0), self.monitor))
        self.addCleanup(web.server_close)
        self.addCleanup(web.shutdown)
        self.poll()

        def request(method, path):
            c = http.client.HTTPConnection("127.0.0.1", web.server_port, timeout=3)
            c.request(method, path)
            r = c.getresponse()
            result = r.status, r.getheader("Cache-Control"), r.read()
            c.close()
            return result

        self.assertEqual(request("GET", "/healthz"), (200, "no-store", b"ok"))
        self.assertEqual(request("GET", "/api/data"), (200, "no-store", self.monitor.data()))
        self.assertEqual(request("GET", "/api/history/60")[0], 200)
        for method, path in (("GET", "/api/history/61"), ("GET", "/api/history/"), ("GET", "/server.py"), ("GET", "/../server.py"), ("POST", "/api/data")):
            self.assertEqual(request(method, path)[0], 404, path)


    def web(self):
        web = serve(server.Server(("127.0.0.1", 0), self.monitor))
        self.addCleanup(web.server_close)
        self.addCleanup(web.shutdown)

        def get(path):
            c = http.client.HTTPConnection("127.0.0.1", web.server_port, timeout=8)
            c.request("GET", path)
            r = c.getresponse()
            result = r.status, r.read()
            c.close()
            self.assertNotIn(KEY.encode(), result[1])
            return result
        return get

    def proxy(self, messages):
        proxy = serve(http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeLLM))
        self.addCleanup(proxy.server_close)
        self.addCleanup(proxy.shutdown)
        proxy.seen = []
        proxy.routes = {"/live": (200, b'{"now": 1,  "requests": []}'), "/live/7": (200, {"messages": messages}),
                        "/live/8": (404, b"gone"), "/live/9": (500, b"boom")}
        self.monitor.proxy = f"http://127.0.0.1:{proxy.server_port}"
        return proxy

    def test_live(self):
        proxy, get = self.proxy([]), self.web()
        self.assertEqual(get("/api/live"), (200, b'{"now": 1,  "requests": []}'))  # byte for byte
        self.assertEqual(get("/api/live/7"), (200, b'{"messages": []}'))
        self.assertEqual(get("/api/live/8")[0], 404)
        self.assertEqual(get("/api/live/9")[0], 502)
        self.assertEqual({key for _, key in proxy.seen}, {None})
        seen = len(proxy.seen)
        for path in ("/api/live/", "/api/live/x", "/api/live/-1", "/api/live/7/", "/api/live/7?a=1",
                     "/api/live/../healthz", "/api/live/%37", "/api/tokens/7", "/api/tokens/7/x",
                     "/api/tokens/7/-1", "/api/tokens/../7/0"):
            self.assertEqual(get(path)[0], 404, path)
        self.assertEqual(len(proxy.seen), seen)  # bad ids never reach the proxy
        with socket.socket() as s:  # bound, not listening: refused
            s.bind(("127.0.0.1", 0))
            self.monitor.proxy = f"http://127.0.0.1:{s.getsockname()[1]}"
            for path in ("/api/live", "/api/live/7", "/api/tokens/7/0"):
                status, body = get(path)
                self.assertEqual(status, 502, path)
                self.assertIn("proxy", json.loads(body)["error"])

    def test_tokens(self):
        limit = server.TOKENIZE_LIMIT
        long = "a" * (limit - 1) + "\u20ac" + "tail"  # the limit falls inside the euro sign
        self.proxy([{"role": "user", "text": "hi"}, {"role": "user", "text": long}, {"role": "assistant", "text": None}])
        self.llm.routes["/tokenize"] = (200, {"tokens": [{"id": 1, "piece": "hi"}, {"id": 2, "piece": [226, 130]}]})
        get = self.web()
        status, body = get("/api/tokens/7/0")
        self.assertEqual((status, json.loads(body)), (200, {**self.llm.routes["/tokenize"][1], "truncated": False}))
        self.assertEqual(self.llm.posted, [{"content": "hi", "with_pieces": True}])
        self.assertEqual(self.llm.seen[-1], ("/tokenize", f"Bearer {KEY}"))
        status, body = get("/api/tokens/7/1")
        self.assertTrue(json.loads(body)["truncated"])
        self.assertEqual(self.llm.posted[-1]["content"], "a" * (limit - 1))
        for path in ("/api/tokens/7/2", "/api/tokens/7/3", "/api/tokens/8/0"):
            self.assertEqual(get(path)[0], 404, path)
        self.llm.routes["/tokenize"] = (500, {})
        self.assertEqual(get("/api/tokens/7/0")[0], 502)
        self.llm.delay = 1
        real = server.call
        short = lambda url, path, timeout, *a: real(url, path, 0.2 if path == "/tokenize" else timeout, *a)
        with unittest.mock.patch.object(server, "call", short):
            self.assertEqual(get("/api/tokens/7/0"), (504, b'{"error": "the server is busy"}'))


def metrics(revision=3, socclk=1200, voltage=800, status=1 << 0 | 1 << 36):
    """A gpu_metrics_v1_3 with the fields at their byte offsets in the kernel struct."""
    data = bytearray(120)
    struct.pack_into("<HBB", data, 0, 120, 1, revision)
    struct.pack_into("<HHH", data, 54, 111, socclk, 333)  # current gfxclk, socclk, uclk
    struct.pack_into("<HHH", data, 104, 444, voltage, 555)  # voltage soc, gfx, mem
    struct.pack_into("<Q", data, 112, status)
    return bytes(data)


class HardwareTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.proc, self.sys = Path(tmp.name) / "proc", Path(tmp.name) / "sys"
        self.time = 0.0
        self.hw = hardware.Hardware(self.proc, self.sys, clock=lambda: self.time)
        self.cpuinfo("fpu hypervisor")
        write(self.proc, "loadavg", "1.50 1.00 0.50 2/300 99")
        write(self.proc, "meminfo", "MemTotal:  1000 kB\nMemAvailable:  600 kB\nCached:  100 kB\n"
                                    "SwapTotal:  50 kB\nSwapFree:  20 kB\nHugePages_Total:  0")
        for name, value in (("cpu", 1.5), ("memory", 0.25), ("io", 7)):
            write(self.proc, f"pressure/{name}", f"some avg10={value} avg60=0 total=1\nfull avg10=99 total=0")
        for name in ("sda", "nvme0n1", "loop0", "ram0", "zram0", "dm-0", "md0"):
            (self.sys / "block" / name).mkdir(parents=True)
        self.stat([100, 0, 0, 100, 0, 0, 0, 0], [100, 0, 0, 100, 0, 0, 0, 0])
        self.diskstats(sda=(0, 0, 0))

    def cpuinfo(self, flags):
        write(self.proc, "cpuinfo", f"processor\t: 0\nmodel name\t: Some CPU\ncpu MHz\t\t: 3187.200\nflags\t\t: {flags}")

    def stat(self, *cores):
        rows = [("cpu", [sum(c) for c in zip(*cores)])] + [(f"cpu{i}", c) for i, c in enumerate(cores)]
        write(self.proc, "stat", "".join(f"{n}  {' '.join(map(str, v))} 0 0\n" for n, v in rows) + "intr 5")

    def diskstats(self, **disks):
        names = ["sda1", "loop0", "ram0", "zram0", "dm-0", "md0", *disks]
        write(self.proc, "diskstats", "".join(
            "8 0 {} 1 0 {} 0 1 0 {} 0 0 {} 0\n".format(n, *disks.get(n, (9, 9, 9))) for n in names) + "8 1 short")

    def read(self):
        self.time += 2
        return self.hw.read()

    def test_disk_space_is_counted_as_df_does(self):
        space = hardware.Hardware(self.proc, self.sys, root=self.sys).read()["space"]
        usage = shutil.disk_usage(self.sys)
        self.assertAlmostEqual(space["used"], usage.used, delta=1 << 26)
        self.assertAlmostEqual(space["total"], usage.used + usage.free, delta=1 << 26)

    def test_vm(self):
        first = self.read()
        self.assertEqual(first["cpu"], {"name": "Some CPU", "load": [1.5, 1.0, 0.5], "hidden_by_vm": True,
                                        "pressure_pct": 1.5, "threads": 2})
        self.assertNotIn("disks", first)
        # core 0: 60 busy, 10 idle, 20 iowait, 10 steal; core 1: all idle
        self.stat([160, 0, 0, 110, 20, 0, 0, 10], [100, 0, 0, 200, 0, 0, 0, 0])
        self.diskstats(sda=(4000, 2000, 500), nvme0n1=(1, 1, 1))
        hw = self.read()
        self.assertEqual(hw["cpu"], {**first["cpu"], "usage_pct": 30.0, "steal_pct": 5.0, "iowait_pct": 10.0,
                                     "per_core": [60.0, 0.0]})
        self.assertEqual(hw["mem"], {"total": 1024000, "used": 409600, "available": 614400, "cached": 102400,
                                     "swap_total": 51200, "swap_used": 30720, "pressure_pct": 0.25})
        self.assertEqual(hw["disks"], [{"name": "sda", "read_bps": 1024000, "write_bps": 512000, "busy_pct": 25.0}])
        self.assertEqual(hw["io_pressure_pct"], 7.0)
        self.diskstats(nvme0n1=(3, 1, 1))  # sda is gone
        self.assertEqual(self.read()["disks"], [{"name": "nvme0n1", "read_bps": 512, "write_bps": 0, "busy_pct": 0.0}])

    def test_bare_metal_and_energy_wrap(self):
        self.cpuinfo("fpu")
        cpu = self.sys / "devices/system/cpu"
        write(cpu, "cpu0/cpufreq/scaling_cur_freq", 800_000)
        write(cpu, "cpu1/cpufreq/scaling_cur_freq", 5_000_000)
        for name, value in {"hwmon0/name": "nvme", "hwmon0/temp1_input": 99000, "hwmon1/name": "coretemp",
                            "hwmon1/temp1_input": 55000, "hwmon1/temp1_label": "Package id 0",
                            "hwmon1/temp2_input": 70000, "hwmon1/temp2_label": "Core 0"}.items():
            write(self.sys / "class/hwmon", name, value)
        rapl = self.sys / "class/powercap/intel-rapl:0"
        write(rapl, "max_energy_range_uj", 1_000_000_000)
        write(rapl, "energy_uj", 900_000_000)
        cpu = self.read()["cpu"]
        self.assertEqual((cpu["freq_mhz"], cpu["temp_c"], cpu["hidden_by_vm"]),
                         ({"avg": 2900, "min": 800, "max": 5000}, 55.0, False))
        self.assertNotIn("power_w", cpu)
        write(rapl, "energy_uj", 960_000_000)
        self.assertEqual(self.read()["cpu"]["power_w"], 30.0)
        write(rapl, "energy_uj", 40_000_000)  # wrapped
        self.assertEqual(self.read()["cpu"]["power_w"], 40.0)
        (rapl / "energy_uj").unlink()
        self.assertNotIn("power_w", self.read()["cpu"])

    def test_nothing_or_odd(self):
        empty = hardware.Hardware(self.sys / "no", self.sys / "no", root=self.sys / "no")
        self.assertEqual((empty.read(), hardware.read_gpus(self.sys / "no")), ({}, []))
        for name in ("stat", "loadavg", "meminfo", "diskstats", "cpuinfo", "pressure/cpu"):
            write(self.proc, name, "cpu x y\n\ngarbage")
        self.hw.root = self.sys / "no"
        self.hw.read()
        self.assertEqual(self.read(), {"mem": {"pressure_pct": 0.25}, "io_pressure_pct": 7.0})

    def test_two_gpus(self):
        slot = self.sys / "devices/pci0000:00/0000:00:01.0"
        bridge, gpu = slot / "0000:01:00.0", slot / "0000:01:00.0/0000:02:00.0"
        for dev, speed, width in ((slot, "32.0", 16), (bridge, "8.0", 16), (gpu, "32.0", 16)):
            for which in ("current", "max"):
                write(dev, f"{which}_link_speed", f"{speed} GT/s PCIe")
                write(dev, f"{which}_link_width", width)
        for name, value in {"mem_info_vram_total": 16, "mem_info_vram_vendor": "samsung",
                            "pp_dpm_sclk": "0: 500Mhz\n1: 3265Mhz *\n2: 2520Mhz", "pp_dpm_mclk": "0: 96Mhz *\n1: 1258Mhz",
                            "pp_dpm_fclk": "0: 313Mhz\n1: 1927Mhz *", "pp_dpm_socclk": "0: 417Mhz *",
                            "pp_power_profile_mode": "NAME\n 0 BOOTUP_DEFAULT :\n    0( GFXCLK) 0\n 1 3D_FULL_SCREEN*:",
                            "hwmon/hwmon0/in0_input": 40, "hwmon/hwmon0/fan1_max": 5000, "hwmon/hwmon0/pwm1": 51,
                            "hwmon/hwmon0/pwm1_max": 255, "hwmon/hwmon0/temp2_input": 51000,
                            "hwmon/hwmon0/temp2_crit": 110000, "hwmon/hwmon0/temp2_label": "junction"}.items():
            write(gpu, name, value)
        (gpu / "gpu_metrics").write_bytes(metrics())
        second = self.sys / "class/drm/card2/device"
        write(second, "mem_info_vram_total", 8)
        (second / "gpu_metrics").write_bytes(metrics(revision=4))
        (self.sys / "class/drm/card1").mkdir()
        (self.sys / "class/drm/card1/device").symlink_to(gpu)
        first, other = hardware.read_gpus(self.sys)
        self.assertEqual(first, {
            "card": "card1", "vram_total": 16, "voltage_mv": 40, "fan_max_rpm": 5000, "fan_pct": 20.0,
            "temps": {"junction": 51.0}, "temps_crit": {"junction": 110.0}, "sclk_max_mhz": 2520,
            "mclk_max_mhz": 1258, "fclk_mhz": 1927, "socclk_mhz": 1200, "throttle": ["PPT0", "TEMP_HOTSPOT"],
            "pcie_gts": 8.0, "pcie_width": 16, "pcie_max_gts": 8.0, "pcie_max_width": 16,
            "power_profile": "3D_FULL_SCREEN", "vram_vendor": "samsung"})
        self.assertEqual(other, {"card": "card2", "vram_total": 8})
        (second / "gpu_metrics").write_bytes(metrics(socclk=0xffff, status=0))
        self.assertEqual(hardware.read_gpus(self.sys)[1], {"card": "card2", "vram_total": 8, "voltage_mv": 800,
                                                            "throttle": []})
        for odd in (b"", metrics()[:50], metrics(voltage=0xffff, socclk=0xffff, status=2**64 - 1)):
            (second / "gpu_metrics").write_bytes(odd)
            self.assertEqual(hardware.read_gpus(self.sys)[1], {"card": "card2", "vram_total": 8})


if __name__ == "__main__":
    unittest.main()
