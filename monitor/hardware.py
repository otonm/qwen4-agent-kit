"""CPU, memory, disk and GPU readings from /proc and /sys. A missing or odd file only drops its key."""
import os
import re
import struct
import time
from pathlib import Path

PCI = re.compile(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]")
# struct gpu_metrics_v1_3 of the kernel's kgd_pp_interface.h
METRICS_V1_3 = struct.Struct("<HBB6H3HHQQ7H7HIHHHHII4HQ3HHQ")
# SMU_THROTTLER_*_BIT of the kernel's amdgpu_smu.h
THROTTLERS = {
    0: "PPT0", 1: "PPT1", 2: "PPT2", 3: "PPT3", 4: "SPL", 5: "FPPT", 6: "SPPT", 7: "SPPT_APU",
    16: "TDC_GFX", 17: "TDC_SOC", 18: "TDC_MEM", 19: "TDC_VDD", 20: "TDC_CVIP", 21: "EDC_CPU", 22: "EDC_GFX",
    23: "APCC", 32: "TEMP_GPU", 33: "TEMP_CORE", 34: "TEMP_MEM", 35: "TEMP_EDGE", 36: "TEMP_HOTSPOT",
    37: "TEMP_SOC", 38: "TEMP_VR_GFX", 39: "TEMP_VR_SOC", 40: "TEMP_VR_MEM0", 41: "TEMP_VR_MEM1",
    42: "TEMP_LIQUID0", 43: "TEMP_LIQUID1", 44: "VRHOT0", 45: "VRHOT1", 46: "PROCHOT_CPU", 47: "PROCHOT_GFX",
    56: "PPM", 57: "FIT"}


def read_text(path):
    try:
        return path.read_text().strip()
    except (OSError, UnicodeError):
        return None


def read_int(path):
    try:
        return int(read_text(path))
    except (TypeError, ValueError):
        return None


def present(**values):
    return {k: v for k, v in values.items() if v is not None}


def pressure(path):
    m = re.search(r"^some avg10=(\d+(?:\.\d+)?)", read_text(path) or "", re.M)
    return float(m[1]) if m else None


def metrics(path):
    """What is taken from gpu_metrics; {} for any version but 1.3."""
    try:
        data = path.read_bytes()
        v = METRICS_V1_3.unpack_from(data)
    except (OSError, struct.error):
        return {}
    if v[:3] != (METRICS_V1_3.size, 1, 3):
        return {}
    # Positions in the unpacked tuple: current_socclk, voltage_gfx, indep_throttle_status.
    socclk, voltage, status = v[23], v[-4], v[-1]
    out = {}
    if socclk != 0xffff:
        out["socclk_mhz"] = socclk
    if voltage != 0xffff:
        out["voltage_mv"] = voltage
    if status != 0xffffffffffffffff:
        out["throttle"] = [THROTTLERS.get(i, f"BIT{i}") for i in range(64) if status >> i & 1]
    return out


def link(dev, which):
    """(GT/s, lanes) of the PCIe link above a device, or None."""
    try:
        speed = float(read_text(dev / f"{which}_link_speed").split()[0])
        width = int(read_text(dev / f"{which}_link_width"))
    except (AttributeError, IndexError, ValueError):
        return None
    return (speed, width) if speed > 0 and 0 < width <= 32 else None


def pcie(dev):
    # A card with its own bridge shows a fast internal link on the GPU; the slot's link is further up.
    try:
        dev = dev.resolve()
    except (OSError, RuntimeError):
        return {}
    chain = [dev]
    for parent in dev.parents:
        if not PCI.fullmatch(parent.name):
            break
        chain.append(parent)
    out = {}
    current = [x for x in (link(d, "current") for d in chain) if x]
    if current:
        out["pcie_gts"], out["pcie_width"] = min(current, key=lambda x: x[0] * x[1])
    maximum = [x for x in (link(d, "max") for d in chain) if x]
    if maximum:
        out["pcie_max_gts"], out["pcie_max_width"] = (min(column) for column in zip(*maximum))
    return out


def read_gpus(sysfs):
    gpus = []
    drm = Path(sysfs) / "class/drm"
    try:
        cards = sorted((p for p in drm.iterdir() if re.fullmatch(r"card\d+", p.name)), key=lambda p: int(p.name[4:]))
    except OSError:
        return gpus
    for card in cards:
        dev = card / "device"
        if read_int(dev / "mem_info_vram_total") is None:
            continue
        gpu = {"card": card.name}

        def put(key, path, scale=1):
            v = read_int(path)
            if v is not None:
                gpu[key] = v if scale == 1 else v / scale

        put("busy_pct", dev / "gpu_busy_percent")
        put("mem_busy_pct", dev / "mem_busy_percent")
        for kind in ("vram", "gtt"):
            put(f"{kind}_used", dev / f"mem_info_{kind}_used")
            put(f"{kind}_total", dev / f"mem_info_{kind}_total")
        temps, crit = {}, {}
        for hw in sorted(dev.glob("hwmon/hwmon*")):
            put("power_w", hw / "power1_average", 1e6)
            if "power_w" not in gpu:
                put("power_w", hw / "power1_input", 1e6)
            put("power_cap_w", hw / "power1_cap", 1e6)
            put("fan_rpm", hw / "fan1_input")
            put("fan_max_rpm", hw / "fan1_max")
            pwm, pwm_max = read_int(hw / "pwm1"), read_int(hw / "pwm1_max")
            if pwm is not None and pwm_max:
                gpu["fan_pct"] = round(100 * pwm / pwm_max, 1)
            put("voltage_mv", hw / "in0_input")
            put("sclk_mhz", hw / "freq1_input", 1e6)
            put("mclk_mhz", hw / "freq2_input", 1e6)
            for f in sorted(hw.glob("temp*_input")):
                label = read_text(f.with_name(f.name.replace("_input", "_label")))
                if not label:
                    continue
                for out, path in ((temps, f), (crit, f.with_name(f.name.replace("_input", "_crit")))):
                    value = read_int(path)
                    if value is not None:
                        out[label] = value / 1000
        if temps:
            gpu["temps"] = temps
        if crit:
            gpu["temps_crit"] = crit
        for clock in ("sclk", "mclk", "fclk", "socclk"):
            levels = re.findall(r"^\s*\w+:\s*(\d+)\s*mhz[ \t]*(\*?)", read_text(dev / f"pp_dpm_{clock}") or "",
                                re.M | re.I)
            if levels and clock in ("sclk", "mclk"):
                # The last level: a middle one is the current clock, which can boost above it.
                gpu[f"{clock}_max_mhz"] = int(levels[-1][0])
            elif levels:
                gpu.update((f"{clock}_mhz", int(mhz)) for mhz, star in levels if star)
        table = metrics(dev / "gpu_metrics")
        if "voltage_mv" in gpu:
            table.pop("voltage_mv", None)
        gpu.update(table)
        gpu.update(pcie(dev))
        profile = re.search(r"^\s*\d+\s+(\w+)\s*\*", read_text(dev / "pp_power_profile_mode") or "", re.M)
        if profile:
            gpu["power_profile"] = profile[1]
        vendor = read_text(dev / "mem_info_vram_vendor")
        if vendor:
            gpu["vram_vendor"] = vendor
        gpus.append(gpu)
    return gpus


class Hardware:
    """The "hw" object; rates are differences to the previous call of read()."""

    def __init__(self, proc="/proc", sysfs="/sys", clock=time.monotonic, root="/"):
        self.proc, self.sys, self.clock, self.root = Path(proc), Path(sysfs), clock, root
        self.cpu_info = None  # constant, and reading it can wake every core
        self.stat, self.disks, self.energy = {}, {}, None  # previous samples

    def info(self):
        if self.cpu_info is None:
            text = read_text(self.proc / "cpuinfo")
            if not text:
                return None, None
            name = re.search(r"^model name\s*:\s*(.+)$", text, re.M)
            flags = re.search(r"^flags\s*:(.*)$", text, re.M)
            self.cpu_info = (name and name[1], "hypervisor" in flags[1].split() if flags else None)
        return self.cpu_info

    def usage(self):
        """threads, usage_pct, per_core, steal_pct, iowait_pct from /proc/stat."""
        now = {}
        for line in (read_text(self.proc / "stat") or "").splitlines():
            name, *fields = line.split() or [""]
            if re.fullmatch(r"cpu\d*", name):
                try:
                    # guest and guest_nice are already part of user and nice.
                    now[name] = [int(x) for x in fields[:8]] + [0] * (8 - len(fields[:8]))
                except ValueError:
                    continue
        before, self.stat = self.stat, now

        def percent(name):
            """(used, steal, iowait), or None without a usable difference."""
            if name not in now or name not in before:
                return None
            d = [max(0, a - b) for a, b in zip(now[name], before[name])]
            total = sum(d)
            if not total:
                return None
            idle, iowait, steal = d[3], d[4], d[7]
            return tuple(round(100 * x / total, 1) for x in (total - idle - iowait - steal, steal, iowait))

        cores = sorted((n for n in now if n != "cpu"), key=lambda n: int(n[3:]))
        out = {"threads": len(cores)} if cores else {}
        total = percent("cpu")
        if total:
            out["usage_pct"], out["steal_pct"], out["iowait_pct"] = total
        per_core = [percent(n) for n in cores]
        if per_core and all(per_core):
            out["per_core"] = [p[0] for p in per_core]
        return out

    def frequency(self):
        """MHz from cpufreq only: /proc/cpuinfo shows a nominal value in a VM."""
        khz = [read_int(p) for p in self.sys.glob("devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq")]
        mhz = [v / 1000 for v in khz if v is not None]
        if mhz:
            return {"avg": round(sum(mhz) / len(mhz)), "min": round(min(mhz)), "max": round(max(mhz))}

    def temperature(self):
        """The hottest package."""
        packages = []
        for hw in self.sys.glob("class/hwmon/hwmon*"):
            if read_text(hw / "name") not in ("coretemp", "k10temp", "zenpower"):
                continue
            temps = {}
            for f in hw.glob("temp*_input"):
                value = read_int(f)
                if value is not None:
                    temps[read_text(f.with_name(f.name.replace("_input", "_label"))) or f.name] = value / 1000
            # Tdie is the real temperature where Tctl carries an offset.
            main = ([v for k, v in temps.items() if k == "Tdie" or k.startswith("Package id")]
                    or [v for k, v in temps.items() if k == "Tctl"] or list(temps.values()))
            if main:
                packages.append(max(main))
        return max(packages, default=None)

    def power(self):
        """Package watts from the RAPL energy counter; usually readable by root only."""
        rapl = self.sys / "class/powercap/intel-rapl:0"
        energy, now = read_int(rapl / "energy_uj"), self.clock()
        before, self.energy = self.energy, None if energy is None else (energy, now)
        if energy is None or before is None or now <= before[1]:
            return None
        used = energy - before[0]
        if used < 0:
            wrap = read_int(rapl / "max_energy_range_uj")
            if wrap is None:
                return None
            used += wrap
        return round(used / (now - before[1]) / 1e6, 1)

    def memory(self):
        kb = dict(re.findall(r"^(\w+):\s+(\d+) kB$", read_text(self.proc / "meminfo") or "", re.M))
        kb = {k: int(v) * 1024 for k, v in kb.items()}

        def used(total, free):
            if total in kb and free in kb:
                return kb[total] - kb[free]

        return present(total=kb.get("MemTotal"), used=used("MemTotal", "MemAvailable"),
                       available=kb.get("MemAvailable"), cached=kb.get("Cached"), swap_total=kb.get("SwapTotal"),
                       swap_used=used("SwapTotal", "SwapFree"), pressure_pct=pressure(self.proc / "pressure/memory"))

    def disk_rates(self):
        """Whole disks only: no partitions, and nothing whose I/O also shows on the disk below it."""
        try:
            # /sys/block has no partitions.
            whole = {p.name for p in (self.sys / "block").iterdir() if not re.match(r"loop|z?ram|dm-|md|fd", p.name)}
        except OSError:
            whole = set()
        now, clock = {}, self.clock()
        for line in (read_text(self.proc / "diskstats") or "").splitlines():
            f = line.split()
            try:
                if f[2] in whole:
                    now[f[2]] = (int(f[5]), int(f[9]), int(f[12]), clock)  # sectors read and written, ms busy
            except (IndexError, ValueError):
                continue
        before, self.disks = self.disks, now
        out = []
        for name, (read, written, busy, at) in sorted(now.items()):
            if name not in before:
                continue
            d_read, d_written, d_busy = (a - b for a, b in zip((read, written, busy), before[name]))
            seconds = at - before[name][3]
            if seconds > 0 and min(d_read, d_written, d_busy) >= 0:
                out.append({"name": name, "read_bps": round(d_read * 512 / seconds),
                            "write_bps": round(d_written * 512 / seconds),
                            "busy_pct": round(min(100, d_busy / seconds / 10), 1)})
        return out

    def space(self):
        """The disk that holds docker's data: in a container, that is what / is stored on. Counted as df does."""
        try:
            v = os.statvfs(self.root)
        except OSError:
            return None
        used = (v.f_blocks - v.f_bfree) * v.f_frsize
        return {"used": used, "total": used + v.f_bavail * v.f_frsize}

    def read(self):
        name, hypervisor = self.info()
        freq = self.frequency()
        try:
            load = [float(x) for x in read_text(self.proc / "loadavg").split()[:3]]
        except (AttributeError, ValueError):
            load = None
        cpu = {**present(name=name, load=load or None, freq_mhz=freq, temp_c=self.temperature(), power_w=self.power(),
                         hidden_by_vm=None if hypervisor is None else hypervisor and freq is None,
                         pressure_pct=pressure(self.proc / "pressure/cpu")), **self.usage()}
        hw = {"cpu": cpu, "mem": self.memory(), "disks": self.disk_rates(), "space": self.space(),
              "io_pressure_pct": pressure(self.proc / "pressure/io")}
        return {k: v for k, v in hw.items() if v not in (None, {}, [])}
