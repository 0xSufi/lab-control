#!/usr/bin/env python3
"""labctl telemetry agent.

Runs on every lab node (piped over SSH, nothing is installed remotely).
Emits one JSON object per line on stdout:
  {"t":"inv",  ...}   static inventory, runtimes, model catalogue   (start + every 90s)
  {"t":"fast", ...}   cpu / mem / gpu / net / io                    (every second)
  {"t":"slow", ...}   disks, processes, ports, serving, deployments (every 4s)
Stdlib only, Python 3.8+.
"""
import glob
import json
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time

CFG = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}
HOME = os.path.expanduser("~")
LABDIR = os.path.join(HOME, ".labctl")
INTERVAL = float(CFG.get("interval", 1.0))
OUT_LOCK = threading.Lock()


def X(p):
    return os.path.expanduser(p) if p else p


def emit(obj):
    line = json.dumps(obj, separators=(",", ":"))
    with OUT_LOCK:
        try:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()
        except (BrokenPipeError, OSError):
            os._exit(0)


def rd(path, default=""):
    try:
        with open(path) as f:
            return f.read()
    except Exception:
        return default


def sh(cmd, timeout=6):
    try:
        r = subprocess.run(cmd, shell=isinstance(cmd, str), stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=timeout)
        return r.stdout.decode("utf-8", "replace")
    except Exception:
        return ""


def num(s):
    s = (s or "").strip()
    try:
        return float(s)
    except ValueError:
        return None


# ───────────────────────── GPU (persistent nvidia-smi) ─────────────────────────
GPU = {}          # index -> dict
GPU_APPS = []     # list of {gpu, pid, mem, name}
GPU_FIELDS = ("index,uuid,name,memory.total,memory.used,utilization.gpu,temperature.gpu,"
              "power.draw,power.limit,fan.speed,clocks.gr,utilization.memory")
HAVE_NVSMI = bool(sh("command -v nvidia-smi").strip())


def gpu_loop():
    while True:
        try:
            p = subprocess.Popen(
                ["nvidia-smi", "--query-gpu=" + GPU_FIELDS, "--format=csv,noheader,nounits", "-l", "1"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            for raw in p.stdout:
                f = [x.strip() for x in raw.decode("utf-8", "replace").split(",")]
                if len(f) < 11:
                    continue
                idx = int(num(f[0]) or 0)
                GPU[idx] = {
                    "i": idx, "uuid": f[1], "name": f[2].replace("NVIDIA ", "").replace("GeForce ", ""),
                    "mt": num(f[3]), "mu": num(f[4]), "u": num(f[5]), "temp": num(f[6]),
                    "pw": num(f[7]), "pl": num(f[8]), "fan": num(f[9]), "clk": num(f[10]),
                    "ts": time.time(),
                }
            p.wait()
        except Exception:
            pass
        time.sleep(3)


def gpu_apps():
    out = sh(["nvidia-smi", "--query-compute-apps=gpu_uuid,pid,used_memory,process_name",
              "--format=csv,noheader,nounits"], timeout=5)
    apps = []
    uuid2idx = {g["uuid"]: g["i"] for g in GPU.values()}
    for line in out.splitlines():
        f = [x.strip() for x in line.split(",", 3)]
        if len(f) < 4:
            continue
        pid = int(num(f[1]) or 0)
        apps.append({"gpu": uuid2idx.get(f[0], 0), "pid": pid, "mem": num(f[2]) or 0,
                     "name": os.path.basename(f[3].split(" ")[0])[:40]})
    return apps


# ───────────────────────── fast metrics ─────────────────────────
_prev_cpu = {}
_prev_net = None
_prev_io = None


def cpu_sample():
    res = {}
    for line in rd("/proc/stat").splitlines():
        if not line.startswith("cpu"):
            break
        p = line.split()
        v = list(map(int, p[1:9]))
        idle = v[3] + v[4]
        tot = sum(v)
        pt, pi = _prev_cpu.get(p[0], (tot, idle))
        _prev_cpu[p[0]] = (tot, idle)
        d = tot - pt
        res[p[0]] = round(100.0 * (d - (idle - pi)) / d, 1) if d > 0 else 0.0
    cores = [res[k] for k in sorted((k for k in res if k != "cpu"), key=lambda s: int(s[3:]))]
    return res.get("cpu", 0.0), cores


def mem_sample():
    m = {}
    for line in rd("/proc/meminfo").splitlines():
        k, _, v = line.partition(":")
        if k in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree", "Cached", "Buffers", "MemFree"):
            m[k] = int(v.split()[0]) * 1024
    return {"total": m.get("MemTotal", 0), "avail": m.get("MemAvailable", 0),
            "cache": m.get("Cached", 0) + m.get("Buffers", 0),
            "swt": m.get("SwapTotal", 0), "swf": m.get("SwapFree", 0)}


def phys_ifaces():
    out = []
    for p in glob.glob("/sys/class/net/*"):
        n = os.path.basename(p)
        if os.path.exists(p + "/device") and rd(p + "/operstate").strip() == "up":
            out.append(n)
    return out


def net_sample():
    global _prev_net
    ifs = set(phys_ifaces())
    rx = tx = 0
    for line in rd("/proc/net/dev").splitlines()[2:]:
        n, _, rest = line.partition(":")
        if n.strip() in ifs:
            f = rest.split()
            rx += int(f[0])
            tx += int(f[8])
    now = time.time()
    r = (0.0, 0.0)
    if _prev_net:
        dt = max(now - _prev_net[0], 1e-3)
        r = (max(rx - _prev_net[1], 0) / dt, max(tx - _prev_net[2], 0) / dt)
    _prev_net = (now, rx, tx)
    return r


def io_sample():
    global _prev_io
    rdb = wrb = 0
    for line in rd("/proc/diskstats").splitlines():
        f = line.split()
        if len(f) < 10:
            continue
        n = f[2]
        if re.match(r"^(sd[a-z]+|nvme\d+n\d+|vd[a-z]+|mmcblk\d+)$", n):
            rdb += int(f[5]) * 512
            wrb += int(f[9]) * 512
    now = time.time()
    r = (0.0, 0.0)
    if _prev_io:
        dt = max(now - _prev_io[0], 1e-3)
        r = (max(rdb - _prev_io[1], 0) / dt, max(wrb - _prev_io[2], 0) / dt)
    _prev_io = (now, rdb, wrb)
    return r


_temp_path = None


def cpu_temp():
    global _temp_path
    if _temp_path is None:
        _temp_path = ""
        for h in glob.glob("/sys/class/hwmon/hwmon*"):
            if rd(h + "/name").strip() in ("k10temp", "coretemp", "zenpower"):
                _temp_path = h + "/temp1_input"
                break
        if not _temp_path:
            zs = glob.glob("/sys/class/thermal/thermal_zone*/temp")
            _temp_path = "ZONES" if zs else ""
    if _temp_path == "ZONES":
        vals = [num(rd(z)) for z in glob.glob("/sys/class/thermal/thermal_zone*/temp")]
        vals = [v for v in vals if v]
        return round(max(vals) / 1000.0, 1) if vals else None
    v = num(rd(_temp_path)) if _temp_path else None
    return round(v / 1000.0, 1) if v else None


# ───────────────────────── slow metrics ─────────────────────────
FS_OK = {"ext4", "ext3", "xfs", "btrfs", "zfs", "f2fs", "ntfs", "ntfs3", "exfat", "fuseblk", "fuse.sshfs", "nfs", "nfs4"}


def disks():
    out, seen = [], set()
    for line in rd("/proc/mounts").splitlines():
        f = line.split()
        if len(f) < 3 or f[2] not in FS_OK:
            continue
        dev, mnt, fs = f[0], f[1].replace("\\040", " "), f[2]
        opts = f[3] if len(f) > 3 else ""
        if dev in seen or mnt.startswith(("/boot", "/snap", "/var/lib/docker", "/run")):
            continue
        seen.add(dev)
        try:
            s = os.statvfs(mnt)
        except Exception:
            continue
        tot = s.f_blocks * s.f_frsize
        if tot < 2 * 2 ** 30:
            continue
        out.append({"mnt": mnt, "dev": dev[-28:], "src": dev, "fs": fs, "total": tot, "free": s.f_bavail * s.f_frsize,
                    "reserved": max(s.f_bfree - s.f_bavail, 0) * s.f_frsize, "inodes": s.f_files, "ifree": s.f_ffree,
                    "ro": "ro" in opts.split(","), "opts": ",".join(o for o in opts.split(",") if o in (
                        "ro", "noatime", "relatime", "nodiratime", "discard", "nosuid", "nodev", "noexec", "sync")),
                    "remote": fs in ("fuse.sshfs", "nfs", "nfs4")})
    return out


def listen_ports():
    ports = {}
    for line in sh("ss -ltnH", timeout=4).splitlines():
        f = line.split()
        if len(f) < 4:
            continue
        addr, _, port = f[3].rpartition(":")
        try:
            port = int(port)
        except ValueError:
            continue
        addr = addr.strip("[]").split("%")[0]
        pub = addr in ("0.0.0.0", "*", "::") or not addr.startswith(("127.", "::1"))
        ports[port] = ports.get(port, False) or pub
    return ports


CLK = os.sysconf("SC_CLK_TCK")
PAGE = os.sysconf("SC_PAGE_SIZE")
_prev_proc = {}
_prev_proc_t = 0.0
BOOT = time.time() - float((rd("/proc/uptime") or "0 0").split()[0])
NCPU = os.cpu_count() or 1


def classify(argv):
    """Return (runtime, role) for a serving process, or None."""
    if not argv:
        return None
    a0 = os.path.basename(argv[0])
    joined = " ".join(argv[:12])
    if a0 == "llama-server":
        return "llamacpp"
    if a0 == "ds4-server":
        return "ds4"
    if "serve/server.py" in joined or "serve.server" in joined:
        if "strata" in joined:
            return "strata"
    if a0 in ("strata", "strata-engine") and "--serve" in argv:
        return "strata-engine"
    if "jev.server" in argv[:6] or any(x.endswith("jev/server.py") for x in argv[:4]):
        return "jev"
    if a0 == "ollama" and len(argv) > 1 and argv[1] == "serve":
        return "ollama"
    if ("vllm" in a0 and "serve" in argv) or "vllm.entrypoints" in joined:
        return "vllm"
    return None


def argval(argv, *names):
    for i, a in enumerate(argv):
        if a in names and i + 1 < len(argv):
            return argv[i + 1]
        for n in names:
            if a.startswith(n + "="):
                return a[len(n) + 1:]
    return None


def unit_of(pid):
    cg = rd("/proc/%d/cgroup" % pid).strip().splitlines()
    path = cg[-1].split("::", 1)[-1] if cg else ""
    m = re.search(r"([^/]+\.service)$", path)
    if not m:
        return None, None, path
    unit = m.group(1)
    scope = "user" if "/user@" in path else "system"
    if unit.startswith(("user@", "session-")):
        return None, None, path
    return unit, scope, path


def scan_procs():
    global _prev_proc, _prev_proc_t
    now = time.time()
    dt = max(now - _prev_proc_t, 1e-3) if _prev_proc_t else None
    cur, procs, serving = {}, [], []
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        pid = int(d)
        st = rd("/proc/%s/stat" % d)
        if not st:
            continue
        try:
            rp = st.rindex(")")
            comm = st[st.index("(") + 1:rp]
            f = st[rp + 2:].split()
            ticks = int(f[11]) + int(f[12])
            rss = int(f[21]) * PAGE
            ppid = int(f[1])
            start = BOOT + int(f[19]) / CLK
        except Exception:
            continue
        cur[pid] = ticks
        cpu = 0.0
        if dt and pid in _prev_proc:
            cpu = 100.0 * (ticks - _prev_proc[pid]) / CLK / dt
        heavy = cpu >= 3.0 or rss > 400 * 2 ** 20
        cand = comm in ("llama-server", "ds4-server", "ollama", "strata", "strata-engine") or comm.startswith(("python", "vllm"))
        if not (heavy or cand):
            continue
        raw = rd("/proc/%s/cmdline" % d)
        argv = [a for a in raw.split("\0") if a] if raw else []
        if heavy:
            procs.append({"pid": pid, "cpu": round(cpu, 1), "rss": rss, "name": comm, "thr": int(f[17]), "nice": int(f[16]),
                          "start": int(start), "st": f[0], "cmd": " ".join(argv)[:160] or comm})
        rt = classify(argv) if cand else None
        if rt:
            unit, scope, _ = unit_of(pid)
            port = argval(argv, "--port", "-p") if rt != "ollama" else "11434"
            if port is None and rt in ("ds4", "jev"):
                port = "8000"
            if port is None and rt == "llamacpp":
                port = "8080"
            serving.append({
                "pid": pid, "ppid": ppid, "rt": rt, "rss": rss, "cpu": round(cpu, 1), "start": int(start),
                "port": int(port) if port and str(port).isdigit() else None,
                "bind": argval(argv, "--host") or ("0.0.0.0" if rt == "ollama" else "127.0.0.1"),
                "model": (argval(argv, "--checkpoint") or "checkpoints/jev-repro-0.8b") if rt == "jev" else (argval(argv, "-m", "--model", "--config", "--models-preset") or ""),
                "alias": argval(argv, "--alias", "-a") or (os.path.basename(argval(argv, "--checkpoint") or "jev-repro-0.8b") if rt == "jev" else ""),
                "unit": unit, "scope": scope, "cmd": " ".join(argv)[:600],
            })
    _prev_proc, _prev_proc_t = cur, now
    procs.sort(key=lambda p: (-p["cpu"], -p["rss"]))
    procs = procs[:24]
    for p in procs:
        p["user"] = proc_owner(p["pid"])
        p["grp"] = proc_group(p["pid"])
    return procs, serving


def http_probe(port, timeout=0.8):
    """Returns (state, models) where state: 'up' | 'loading' | 'down'."""
    for path in ("/health", "/v1/models"):
        if path == "/health" and port in NOHEALTH:
            continue
        try:
            s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        except Exception:
            return "down", []
        try:
            s.settimeout(timeout)
            # a key-less bearer costs nothing on open engines and is what key-optional ones (Jev) ask for
            s.sendall(("GET %s HTTP/1.0\r\nHost: localhost\r\nAuthorization: Bearer labctl\r\n\r\n" % path).encode())
            buf = b""
            while len(buf) < 65536:
                c = s.recv(8192)
                if not c:
                    break
                buf += c
        except Exception:
            buf = b""
        finally:
            s.close()
        if not buf:
            continue
        head, _, body = buf.partition(b"\r\n\r\n")
        code = head.split(b" ")[1:2]
        code = int(code[0]) if code and code[0].isdigit() else 0
        if path == "/health":
            if code == 200:
                continue          # healthy: go fetch model list
            if code == 503:
                return "loading", []
            if code == 404:
                NOHEALTH.add(port)        # this server has no /health; stop asking (it only fills its access log)
            continue
        if code == 200:
            try:
                data = json.loads(body.decode("utf-8", "replace"))
                return "up", [m.get("id") or m.get("name") for m in (data.get("data") or data.get("models") or []) if isinstance(m, dict)][:8]
            except Exception:
                return "up", []
        if code in (401, 403):
            return "up", []
    return "loading", []


# ════════════════════════════ network ════════════════════════════
_SKIP_IF = re.compile(r"^(lo$|veth|br-|docker|virbr|cni|flannel|kube|lxc|vnet|tap)")


def _modes(out, key):
    m = re.search(r"^\s*%s:[ \t]*(.*?)(?=^\s*[A-Z][^\n:]*:)" % re.escape(key), out + "\nEnd:", re.M | re.S)
    return sorted({int(x) for x in re.findall(r"(\d+)base", m.group(1))}) if m else []


def _nic_model(n):
    dev = os.path.realpath("/sys/class/net/%s/device" % n)
    if "/usb" in dev:
        p = dev
        for _ in range(3):
            prod = rd(p + "/product").strip()
            if prod:
                if "aspeed" in (rd(p + "/manufacturer") + prod).lower():
                    return "BMC virtual NIC (ASPEED, USB)"
                return (rd(p + "/manufacturer").strip() + " " + prod).strip() + " (USB)"
            p = os.path.dirname(p)
        return "USB network adapter"
    slot = os.path.basename(dev)
    t = sh(["lspci", "-s", slot], 3).strip()
    t = t.split(": ", 1)[1] if ": " in t else ""
    t = re.sub(r"\s*\(rev [0-9a-f]+\)", "", t)
    m = re.search(r"Device ([0-9a-f]{4})$", t)
    drv = os.path.basename(os.path.realpath("/sys/class/net/%s/device/driver" % n))
    if m and re.match(r"^r8\d+$", drv):
        t = t.replace("Device " + m.group(1), "RTL" + m.group(1))
    for junk in (" Semiconductor Co., Ltd.", " Technologies, Inc", " Corporation", " Corp.", " Co., Ltd.", " PCI Express", " Inc."):
        t = t.replace(junk, "")
    return t.strip()


_WOL = {}
_SUDO = []


def have_sudo():
    if not _SUDO:
        _SUDO.append(subprocess.call("sudo -n true", shell=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0)
    return _SUDO[0]


def net_inventory():
    """Every real interface with what the NIC can do, what it negotiated, and what the far end offers."""
    gw = gwdev = ""
    m = re.search(r"default via (\S+) dev (\S+)", sh(["ip", "-4", "route", "show", "default"], 3))
    if m:
        gw, gwdev = m.group(1), m.group(2)
    addrs = {}
    for line in sh(["ip", "-4", "-o", "addr", "show"], 3).splitlines():
        f = line.split()
        if len(f) > 3:
            addrs.setdefault(f[1], []).append(f[3])
    out = []
    for p in sorted(glob.glob("/sys/class/net/*")):
        n = os.path.basename(p)
        if _SKIP_IF.match(n):
            continue
        phys = os.path.exists(p + "/device")
        if not phys and not addrs.get(n):
            continue
        wifi = os.path.exists(p + "/wireless")
        drv = os.path.basename(os.path.realpath(p + "/device/driver")) if phys else ""
        i = {"name": n, "kind": "wifi" if wifi else ("ethernet" if phys else "tunnel"), "state": rd(p + "/operstate").strip(),
             "mac": rd(p + "/address").strip(), "mtu": int(num(rd(p + "/mtu")) or 0), "ips": addrs.get(n, []),
             "driver": drv, "default": n == gwdev}
        if not phys:
            typ = sh(["ip", "-d", "-o", "link", "show", "dev", n], 3)
            i["model"] = "WireGuard tunnel" if " wireguard " in typ else ("Tailscale" if n.startswith("tailscale") else "virtual interface")
            if i["state"] == "unknown":
                i["state"] = "up" if "LOWER_UP" in typ else "down"
            out.append(i)
            continue
        i["model"] = _nic_model(n)
        if wifi:
            lk = sh(["iw", "dev", n, "link"], 3)
            for key, pat in (("freq", r"freq:\s*([\d.]+)"), ("signal", r"signal:\s*(-?\d+)"),
                             ("txrate", r"tx bitrate:\s*([\d.]+)"), ("rxrate", r"rx bitrate:\s*([\d.]+)")):
                mm = re.search(pat, lk)
                if mm:
                    i[key] = float(mm.group(1))
            mm = re.search(r"(EHT|HE|VHT|HT)-", lk)
            i["wifigen"] = {"EHT": "Wi-Fi 7", "HE": "Wi-Fi 6", "VHT": "Wi-Fi 5", "HT": "Wi-Fi 4"}.get(mm.group(1), "") if mm else ""
        else:
            et = sh(["ethtool", n], 5)
            if n not in _WOL:              # Wake-on needs root; ask once per agent run, not on every inventory
                mm = re.search(r"^\s*Wake-on:\s*(\w+)", sh("sudo -n ethtool %s 2>/dev/null" % n, 5), re.M)
                _WOL[n] = mm.group(1) if mm else ""
            i["speed"] = max(int(num(rd(p + "/speed")) or 0), 0)
            i["duplex"] = rd(p + "/duplex").strip()
            i["supported"] = _modes(et, "Supported link modes")
            i["advertised"] = _modes(et, "Advertised link modes")
            i["partner"] = _modes(et, "Link partner advertised link modes")
            mm = re.search(r"Auto-negotiation:\s*(\w+)", et)
            i["autoneg"] = mm.group(1) if mm else ""
            i["wol"] = _WOL.get(n, "")
            mm = re.search(r"Port:\s*(.+)", et)
            i["port"] = mm.group(1).strip() if mm else ""
        out.append(i)
    return {"ifaces": out, "gw": gw, "gwdev": gwdev}


_prev_ifc = {}


def net_ifstats():
    """Per-interface throughput and error counters."""
    now, out = time.time(), {}
    for line in rd("/proc/net/dev").splitlines()[2:]:
        n, _, rest = line.partition(":")
        n = n.strip()
        if _SKIP_IF.match(n):
            continue
        f = rest.split()
        if len(f) < 12:
            continue
        rx, tx = int(f[0]), int(f[8])
        prev = _prev_ifc.get(n)
        _prev_ifc[n] = (now, rx, tx)
        dt = max(now - prev[0], 1e-3) if prev else 1
        out[n] = {"rx": round(max(rx - prev[1], 0) / dt) if prev else 0, "tx": round(max(tx - prev[2], 0) / dt) if prev else 0,
                  "rxb": rx, "txb": tx, "rxe": int(f[2]), "rxd": int(f[3]), "txe": int(f[10]), "txd": int(f[11])}
    return out


RTT = {}


def ping_loop():
    """Round-trip time from this node to every other node and to the gateway."""
    while True:
        peers = dict(CFG.get("peers") or {})
        m = re.search(r"default via (\S+)", sh(["ip", "-4", "route", "show", "default"], 3))
        if m:
            peers["_gw"] = m.group(1)
        seen = {}
        for pid, addr in peers.items():
            if not re.match(r"^[\w.:-]+$", addr or ""):
                continue
            o = sh(["ping", "-n", "-q", "-c", "4", "-i", "0.2", "-W", "1", addr], 6)
            r = re.search(r"= ([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+) ms", o)
            l = re.search(r"([\d.]+)% packet loss", o)
            seen[pid] = {"addr": addr, "loss": float(l.group(1)) if l else 100.0}
            if r:
                seen[pid].update(min=float(r.group(1)), avg=float(r.group(2)), max=float(r.group(3)), jit=float(r.group(4)))
        RTT.clear()
        RTT.update(seen)
        time.sleep(float(CFG.get("ping_interval", 15)))


# ════════════════════════════ cpu power / scheduler ════════════════════════════
CPU_PW = {"w": None, "pk": []}


def power_loop():
    """Package power from the RAPL energy counters.  They are root-only, so one privileged reader is
    started for the life of the agent; it dies with the pipe when the agent goes away."""
    doms = sorted((p for p in glob.glob("/sys/class/powercap/intel-rapl:*") if re.search(r"intel-rapl:\d+$", p)),
                  key=lambda p: int(p.rsplit(":", 1)[1]))
    if not doms:
        return
    maxr = [num(rd(d + "/max_energy_range_uj")) or 2 ** 32 for d in doms]
    files = [d + "/energy_uj" for d in doms]

    def feed():
        if os.access(files[0], os.R_OK):
            while True:
                yield [int(num(rd(f)) or 0) for f in files]
                time.sleep(1)
        elif have_sudo():
            cmd = "sudo -n sh -c 'while :; do cat %s 2>/dev/null | tr \"\\n\" \" \"; echo; sleep 1; done'" % " ".join(files)
            p = subprocess.Popen(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True)
            for line in p.stdout:
                try:
                    v = [int(x) for x in line.split()]
                except ValueError:
                    continue
                if len(v) == len(files):
                    yield v
    prev = None
    for v in feed():
        now = time.time()
        if prev:
            dt = max(now - prev[0], 1e-3)
            pk = []
            for i, (a, b) in enumerate(zip(v, prev[1])):
                d = a - b if a >= b else a + maxr[i] - b
                pk.append(round(d / 1e6 / dt, 1))
            if all(0 <= x < 2000 for x in pk):
                CPU_PW["pk"] = pk
                CPU_PW["w"] = round(sum(pk), 1)
                CPU_PW["ts"] = now
        prev = (now, v)


_freq_paths = []
_prev_ctxt = [0, 0.0]


def cpu_freq():
    if not _freq_paths:
        _freq_paths.extend(glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq") or [""])
    vals = [v for v in (num(rd(p)) for p in _freq_paths if p) if v]
    if not vals:
        return None, None
    return round(sum(vals) / len(vals) / 1000.0), round(max(vals) / 1000.0)


def sched_sample():
    o = {}
    now = time.time()
    for line in rd("/proc/stat").splitlines():
        if line.startswith("procs_running"):
            o["run"] = int(line.split()[1])
        elif line.startswith("procs_blocked"):
            o["blk"] = int(line.split()[1])
        elif line.startswith("ctxt"):
            c = int(line.split()[1])
            if _prev_ctxt[1]:
                o["ctx"] = round((c - _prev_ctxt[0]) / max(now - _prev_ctxt[1], 1e-3))
            _prev_ctxt[0], _prev_ctxt[1] = c, now
    m = re.search(r"some avg10=([\d.]+)", rd("/proc/pressure/cpu"))
    if m:
        o["pcpu"] = float(m.group(1))
    return o


def cpu_inventory():
    b = "/sys/devices/system/cpu/cpu0/cpufreq/"
    return {"gov": rd(b + "scaling_governor").strip(), "drv": rd(b + "scaling_driver").strip(),
            "epp": rd(b + "energy_performance_preference").strip(),
            "fmax": round(max([num(rd(p)) or 0 for p in glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/cpuinfo_max_freq")] or [0]) / 1000.0),
            "fmin": round((num(rd(b + "cpuinfo_min_freq")) or 0) / 1000.0),
            "smt": rd("/sys/devices/system/cpu/smt/active").strip() == "1",
            "rapl": bool(glob.glob("/sys/class/powercap/intel-rapl:0")), "packages": len(glob.glob("/sys/class/powercap/intel-rapl:[0-9]"))}


_users = {}


def proc_owner(pid):
    try:
        uid = os.stat("/proc/%d" % pid).st_uid
    except Exception:
        return ""
    if uid not in _users:
        try:
            import pwd
            _users[uid] = pwd.getpwuid(uid).pw_name
        except Exception:
            _users[uid] = str(uid)
    return _users[uid]


def proc_group(pid):
    """Where a process lives: a container, a systemd unit, or a login session."""
    cg = rd("/proc/%d/cgroup" % pid).strip().splitlines()
    path = cg[-1].split("::", 1)[-1] if cg else ""
    m = re.search(r"docker[-/]([0-9a-f]{12})[0-9a-f]{52}", path)
    if m:
        return "docker:" + m.group(1)
    m = re.search(r"([^/]+)\.service$", path)
    if m:
        return "unit:" + m.group(1)
    m = re.search(r"/(session-[^/]+|app-[^/]+?)(-\d+)?\.scope", path)
    return "session" if m else ""


# ════════════════════════════ storage ════════════════════════════
SMART = {}
SMART_TS = [0.0]
_PCIE = {2.5: "1.0", 5.0: "2.0", 8.0: "3.0", 16.0: "4.0", 32.0: "5.0", 64.0: "6.0"}


def _pcie(speed, width):
    m = re.match(r"([\d.]+) GT/s", speed or "")
    if not m:
        return None
    return {"gts": float(m.group(1)), "gen": _PCIE.get(float(m.group(1)), "?"), "x": int(num(width) or 0)}


def _smart_parse(j):
    o = {"passed": (j.get("smart_status") or {}).get("passed"), "temp": (j.get("temperature") or {}).get("current"),
         "hours": (j.get("power_on_time") or {}).get("hours"), "cycles": j.get("power_cycle_count"),
         "rpm": j.get("rotation_rate"), "form": (j.get("form_factor") or {}).get("name"), "fw": j.get("firmware_version")}
    isp = j.get("interface_speed") or {}
    o["sata_cur"] = (isp.get("current") or {}).get("string")
    o["sata_max"] = (isp.get("max") or {}).get("string")
    n = j.get("nvme_smart_health_information_log")
    if n:
        o.update(wear=n.get("percentage_used"), spare=n.get("available_spare"), spare_thr=n.get("available_spare_threshold"),
                 media_err=n.get("media_errors"), unsafe=n.get("unsafe_shutdowns"), crit=n.get("critical_warning"),
                 written=(n.get("data_units_written") or 0) * 512000, read=(n.get("data_units_read") or 0) * 512000,
                 errlog=n.get("num_err_log_entries"))
    at = {a["id"]: a for a in (j.get("ata_smart_attributes") or {}).get("table", [])}
    if at:
        def raw(i):
            return at[i]["raw"]["value"] if i in at else None
        o.update(realloc=raw(5), pending=raw(197), uncorrect=raw(198), crc=raw(199), downshift=raw(183), unsafe=raw(174))
        if j.get("rotation_rate") == 0:
            for i in (202, 231, 233, 177, 169, 173):
                if i in at and re.search(r"(?i)life|wear|percent", at[i].get("name", "")):
                    o["wear"] = max(0, min(100, 100 - int(at[i].get("value", 100))))
                    break
        lbs = j.get("logical_block_size") or 512
        for i in (241, 246):
            if i in at and "Written" in at[i].get("name", ""):
                o["written"] = raw(i) * lbs
                break
    return o


def smart_refresh(names):
    """SMART for every drive in one privileged call.  -n standby: never spins up a sleeping disk."""
    SMART_TS[0] = time.time()
    names = [n for n in names if re.match(r"^[a-z0-9]+$", n)]
    if not names or not have_sudo() or not sh("command -v smartctl").strip():
        return
    out = sh("sudo -n sh -c 'for d in %s; do echo @@$d; smartctl -j -n standby -a /dev/$d; echo; done' 2>/dev/null" % " ".join(names), 60)
    for block in out.split("@@")[1:]:
        name, _, body = block.partition("\n")
        try:
            j = json.loads(body)
        except Exception:
            continue
        msgs = " ".join(m.get("string", "") for m in (j.get("smartctl") or {}).get("messages", []))
        if "STANDBY" in msgs.upper() or "SLEEP" in msgs.upper():
            SMART.setdefault(name.strip(), {})["standby"] = True
            continue
        o = _smart_parse(j)
        o["ts"] = time.time()
        SMART[name.strip()] = o


def nvme_temp(name):
    m = re.match(r"(nvme\d+)n\d+", name)
    if not m:
        return None
    for p in glob.glob("/sys/class/nvme/%s/hwmon*/temp1_input" % m.group(1)):
        v = num(rd(p))
        if v:
            return round(v / 1000.0)
    return None


def storage_inventory():
    raw = sh(["lsblk", "-J", "-b", "-e7", "-o", "NAME,TYPE,SIZE,ROTA,TRAN,MODEL,SERIAL,REV,FSTYPE,MOUNTPOINTS,SCHED,RM,RO"], 6)
    try:
        devs = json.loads(raw).get("blockdevices", [])
    except Exception:
        devs = []
    drives = []

    def parts(node, acc):
        for c in node.get("children") or []:
            acc.append({"name": c.get("name"), "type": c.get("type"), "size": int(c.get("size") or 0), "fs": c.get("fstype") or "",
                        "mounts": [m for m in (c.get("mountpoints") or []) if m]})
            parts(c, acc)
        return acc
    for d in devs:
        if d.get("type") != "disk" or not int(d.get("size") or 0) or str(d.get("name", "")).startswith(("zram", "ram")):
            continue
        n = d["name"]
        rota = d.get("rota") in (True, "1", 1)
        tran = d.get("tran") or ""
        o = {"name": n, "model": (d.get("model") or "").strip(), "serial": (d.get("serial") or "").strip(), "size": int(d["size"]),
             "rota": rota, "tran": tran, "fw": (d.get("rev") or "").strip(), "sched": d.get("sched") or "",
             "removable": d.get("rm") in (True, "1", 1), "ro": d.get("ro") in (True, "1", 1),
             "kind": "NVMe SSD" if tran == "nvme" else ("USB" if tran == "usb" else ("HDD" if rota else "SATA SSD")),
             "fs": d.get("fstype") or "", "mounts": [m for m in (d.get("mountpoints") or []) if m], "parts": parts(d, [])}
        m = re.match(r"(nvme\d+)n\d+", n)
        if m:
            base = "/sys/class/nvme/%s/device/" % m.group(1)
            o["link"] = _pcie(rd(base + "current_link_speed"), rd(base + "current_link_width"))
            o["link_max"] = _pcie(rd(base + "max_link_speed"), rd(base + "max_link_width"))
            o["fw"] = rd("/sys/class/nvme/%s/firmware_rev" % m.group(1)).strip() or o["fw"]
        drives.append(o)
    if time.time() - SMART_TS[0] > float(CFG.get("smart_interval", 1800)):
        smart_refresh([d["name"] for d in drives if d["tran"] != "usb"])
    for d in drives:
        d["smart"] = SMART.get(d["name"]) or {}
        t = nvme_temp(d["name"])
        if t is not None:
            d["smart"] = dict(d["smart"], temp=t)
    md = []
    for m in re.finditer(r"^(md\d+) : (\w+) (\w+) (.+)\n\s+.*?\[(\d+)/(\d+)\] \[([U_]+)\]", rd("/proc/mdstat"), re.M):
        md.append({"name": m.group(1), "state": m.group(2), "level": m.group(3), "members": re.findall(r"(\w+)\[\d+\]", m.group(4)),
                   "want": int(m.group(5)), "have": int(m.group(6)), "map": m.group(7)})
    return {"drives": drives, "md": md, "smart": bool(SMART), "smartctl": bool(sh("command -v smartctl").strip())}


_prev_ds = {}


def io_stats():
    """Per-device throughput, IOPS, utilisation and latency from /proc/diskstats."""
    now, out = time.time(), {}
    for line in rd("/proc/diskstats").splitlines():
        f = line.split()
        if len(f) < 14:
            continue
        n = f[2]
        if n.startswith(("loop", "ram", "zram")):
            continue
        v = [int(x) for x in f[3:14]]
        prev = _prev_ds.get(n)
        _prev_ds[n] = (now, v)
        if not prev:
            continue
        dt = max(now - prev[0], 1e-3)
        d = [a - b for a, b in zip(v, prev[1])]
        o = {"r": round(d[2] * 512 / dt), "w": round(d[6] * 512 / dt), "ri": round(d[0] / dt, 1), "wi": round(d[4] / dt, 1),
             "ut": round(min(100.0, d[9] / (dt * 10.0)), 1), "ra": round(d[3] / d[0], 2) if d[0] else 0,
             "wa": round(d[7] / d[4], 2) if d[4] else 0, "q": round(d[10] / (dt * 1000.0), 2), "inf": v[8],
             "disk": os.path.exists("/sys/block/" + n)}
        t = nvme_temp(n) if o["disk"] else None
        if t is not None:
            o["temp"] = t
        out[n] = o
    return out


def io_pressure():
    o = {}
    for line in rd("/proc/pressure/io").splitlines():
        k = line.split()[0] if line.split() else ""
        for key, val in re.findall(r"(avg\d+)=([\d.]+)", line):
            o[k + key[3:]] = float(val)
    return o


_prev_pio = {}


def io_top(limit=6):
    """Processes moving the most bytes to and from disk (only those this user may inspect)."""
    now, cur, out = time.time(), {}, []
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open("/proc/%s/io" % d) as f:
                t = f.read()
        except Exception:
            continue
        m = re.search(r"read_bytes: (\d+)\nwrite_bytes: (\d+)", t)
        if not m:
            continue
        v = (int(m.group(1)), int(m.group(2)))
        cur[d] = v
        p = _prev_pio.get(d)
        if p and (v[0] > p[0] or v[1] > p[1]):
            out.append((v[0] - p[0], v[1] - p[1], d))
    dt = max(now - _prev_pio.get("_t", now - 4), 1e-3)
    _prev_pio.clear()
    _prev_pio.update(cur)
    _prev_pio["_t"] = now
    out.sort(key=lambda x: -(x[0] + x[1]))
    return [{"pid": int(d), "name": rd("/proc/%s/comm" % d).strip(), "r": round(r / dt), "w": round(w / dt)}
            for r, w, d in out[:limit] if (r + w) / dt >= 4096]


HEALTH = {}        # port -> (state, models, ts)


NOHEALTH = set()
_steady = {}       # port -> consecutive "up" probes


def health_loop():
    """Probe engine ports: every 2.5 s while one is starting or down, every 20 s once it has been steadily up
    (each probe is a line in the engine's access log)."""
    while True:
        ports = set(HEALTH_PORTS)
        for port in ports:
            last = HEALTH.get(port)
            if last and _steady.get(port, 0) >= 3 and time.time() - last[2] < 20:
                continue
            st, models = http_probe(port)
            _steady[port] = _steady.get(port, 0) + 1 if st == "up" else 0
            HEALTH[port] = (st, models, time.time())
        for p in list(HEALTH):
            if p not in ports:
                HEALTH.pop(p, None)
                _steady.pop(p, None)
                NOHEALTH.discard(p)
        time.sleep(2.5)


HEALTH_PORTS = set()
JEV_NAMES = ["jev-latest", "jev-preview"]      # what a Jev server lists; used when its key check hides the list


def deployments(serving, apps):
    out = []
    specs = []
    for p in sorted(glob.glob(os.path.join(LABDIR, "deployments", "*.json"))):
        try:
            specs.append(json.load(open(p)))
        except Exception:
            continue
    if not specs:
        return out
    units = ["labctl-%s.service" % s["id"] for s in specs]
    raw = sh(["systemctl", "--user", "show"] + units + [
        "-p", "Id,ActiveState,SubState,MainPID,NRestarts,ActiveEnterTimestampMonotonic,Result,UnitFileState,ControlGroup,MemoryCurrent,LoadState"],
        timeout=6)
    info = {}
    for block in raw.strip().split("\n\n"):
        d = dict(l.split("=", 1) for l in block.splitlines() if "=" in l)
        if "Id" in d:
            info[d["Id"]] = d
    appmem = {}
    for a in apps:
        appmem[a["pid"]] = appmem.get(a["pid"], 0) + a["mem"]
    for s in specs:
        d = info.get("labctl-%s.service" % s["id"], {})
        active, sub = d.get("ActiveState", "unknown"), d.get("SubState", "")
        pids = []
        cgp = d.get("ControlGroup") or ""
        if cgp and active in ("active", "activating"):
            pids = [int(x) for x in rd("/sys/fs/cgroup" + cgp + "/cgroup.procs").split() if x.isdigit()]
        vram = sum(appmem.get(p, 0) for p in pids)
        gpus = sorted({a["gpu"] for a in apps if a["pid"] in pids})
        rss = 0
        for p in pids:
            m = re.search(r"VmRSS:\s+(\d+)", rd("/proc/%d/status" % p))
            if m:
                rss += int(m.group(1)) * 1024
        port = s.get("port")
        h = HEALTH.get(port, ("down", [], 0))
        if active == "active":
            state = "online" if h[0] == "up" else "loading"
        elif active == "activating":
            state = "failed" if sub == "auto-restart" else "loading"
        elif active == "failed":
            state = "failed"
        elif active == "deactivating":
            state = "stopping"
        else:
            state = "stopped"
        since = 0
        mono = d.get("ActiveEnterTimestampMonotonic", "")
        if mono.isdigit() and int(mono) > 0 and active == "active":
            since = int(time.time() - (time.clock_gettime(time.CLOCK_MONOTONIC) - int(mono) / 1e6))
        crash = sub == "auto-restart" or (int(d.get("NRestarts", 0) or 0) > 0 and state == "loading" and since and time.time() - since < 45)
        if crash:
            state = "failed"
        out.append({"spec": s, "state": state, "active": active, "sub": sub, "crashloop": bool(crash),
                    "pid": int(d.get("MainPID", 0) or 0), "restarts": int(d.get("NRestarts", 0) or 0),
                    "result": d.get("Result", ""), "enabled": d.get("UnitFileState", "") == "enabled",
                    "vram": vram, "gpus": gpus, "rss": rss, "since": since, "served": h[1] or (JEV_NAMES if s.get("runtime") == "jev" and h[0] == "up" else []), "pids": pids})
    return out


_docker_cache = ([], 0.0)
HAVE_DOCKER = bool(sh("command -v docker").strip())


def docker_ps():
    global _docker_cache
    if not HAVE_DOCKER:
        return []
    if time.time() - _docker_cache[1] < 12:
        return _docker_cache[0]
    out = []
    for line in sh("docker ps -a --format '{{json .}}'", timeout=6).splitlines():
        try:
            c = json.loads(line)
        except Exception:
            continue
        out.append({"id": c.get("ID", "")[:12], "name": c.get("Names", ""), "image": c.get("Image", ""), "state": c.get("State", ""),
                    "status": c.get("Status", ""), "ports": c.get("Ports", "")[:120]})
    out.sort(key=lambda c: c["name"])
    _docker_cache = (out, time.time())
    return out


# ───────────────────────── inventory ─────────────────────────
GGUF_TYPES = {0: "B", 1: "b", 2: "H", 3: "h", 4: "I", 5: "i", 6: "f", 7: "?", 10: "Q", 11: "q", 12: "d"}
FTYPES = {0: "F32", 1: "F16", 2: "Q4_0", 3: "Q4_1", 7: "Q8_0", 8: "Q5_0", 9: "Q5_1", 10: "Q2_K", 11: "Q3_K_S",
          12: "Q3_K_M", 13: "Q3_K_L", 14: "Q4_K_S", 15: "Q4_K_M", 16: "Q5_K_S", 17: "Q5_K_M", 18: "Q6_K",
          19: "IQ2_XXS", 20: "IQ2_XS", 21: "Q2_K_S", 22: "IQ3_XS", 23: "IQ3_XXS", 24: "IQ1_S", 25: "IQ4_NL",
          26: "IQ3_S", 27: "IQ3_M", 28: "IQ2_S", 29: "IQ2_M", 30: "IQ4_XS", 31: "IQ1_M", 32: "BF16"}


def gguf_meta(path, max_keys=400):
    """Read leading GGUF metadata (stops at tokenizer arrays)."""
    meta = {}
    try:
        with open(path, "rb") as f:
            if f.read(4) != b"GGUF":
                return meta
            ver, _nt, nkv = struct.unpack("<IQQ", f.read(20))
            if ver < 2:
                return meta

            def rstr():
                (n,) = struct.unpack("<Q", f.read(8))
                if n > 1 << 20:
                    raise ValueError
                return f.read(n).decode("utf-8", "replace")

            def rval(t):
                if t in GGUF_TYPES:
                    c = GGUF_TYPES[t]
                    return struct.unpack("<" + c, f.read(struct.calcsize(c)))[0]
                if t == 8:
                    return rstr()
                if t == 9:
                    (et, n) = struct.unpack("<IQ", f.read(12))
                    if n > 4096:
                        raise StopIteration
                    return [rval(et) for _ in range(n)]
                raise ValueError

            for _ in range(min(nkv, max_keys)):
                k = rstr()
                (t,) = struct.unpack("<I", f.read(4))
                if k.startswith("tokenizer."):
                    break
                try:
                    v = rval(t)
                except StopIteration:
                    break
                if isinstance(v, (str, int, float, bool)):
                    meta[k] = v
    except Exception:
        pass
    arch = meta.get("general.architecture", "")
    res = {"arch": arch, "title": meta.get("general.name", ""), "params": meta.get("general.size_label", ""),
           "ctx": meta.get(arch + ".context_length"), "layers": meta.get(arch + ".block_count")}
    ft = meta.get("general.file_type")
    if isinstance(ft, int):
        res["ftype"] = FTYPES.get(ft, "")
    return {k: v for k, v in res.items() if v not in (None, "")}


def load_cache():
    try:
        return json.load(open(os.path.join(LABDIR, "cache", "gguf.json")))
    except Exception:
        return {}


def save_cache(c):
    try:
        os.makedirs(os.path.join(LABDIR, "cache"), exist_ok=True)
        tmp = os.path.join(LABDIR, "cache", "gguf.json.tmp")
        json.dump(c, open(tmp, "w"))
        os.replace(tmp, os.path.join(LABDIR, "cache", "gguf.json"))
    except Exception:
        pass


SPLIT_RE = re.compile(r"-(\d{5})-of-(\d{5})\.gguf$")
QUANT_RE = re.compile(r"(?i)(?:^|[-._])((?:IQ|Q)\d(?:_[A-Z0-9]+)*|BF16|F16|F32|MXFP4|NVFP4|q\dkm?)(?=[-._]|$)")


def scan_models():
    cache = load_cache()
    newcache = {}
    found = {}
    deadline = time.time() + 40
    for root in CFG.get("scan_dirs", []):
        root = X(root)
        if not os.path.isdir(root):
            continue
        base_depth = root.rstrip("/").count("/")
        for dp, dn, fn in os.walk(root, followlinks=False):
            if time.time() > deadline:
                break
            if dp.count("/") - base_depth >= int(CFG.get("scan_depth", 5)):
                dn[:] = []
            dn[:] = [d for d in dn if not d.startswith(".") and d not in
                     ("node_modules", "__pycache__", "site-packages", "proc", "sys", "venv", "build", "target")]
            for n in fn:
                if not n.endswith(".gguf"):
                    continue
                p = os.path.join(dp, n)
                try:
                    if os.path.islink(p):
                        continue
                    st = os.stat(p)
                except Exception:
                    continue
                if st.st_size < 50 * 2 ** 20:
                    continue
                found[p] = st
    models, groups = [], {}
    for p, st in sorted(found.items()):
        n = os.path.basename(p)
        m = SPLIT_RE.search(n)
        if m:
            key = p[:m.start()]
            g = groups.setdefault(key, {"parts": [], "size": 0, "n": int(m.group(2))})
            g["parts"].append(p)
            g["size"] += st.st_size
            continue
        groups[p] = {"parts": [p], "size": st.st_size, "n": 1}
    for key, g in groups.items():
        first = sorted(g["parts"])[0]
        st = found[first]
        ck = "%s|%d|%d" % (first, st.st_size, int(st.st_mtime))
        meta = cache.get(ck)
        if meta is None:
            meta = gguf_meta(first)
        newcache[ck] = meta
        n = os.path.basename(first)
        name = SPLIT_RE.sub("", n) if g["n"] > 1 else n[:-5]
        q = QUANT_RE.search(name)
        low = name.lower()
        role = "model"
        if low.startswith("mmproj") or "vision-encoder" in low or meta.get("arch") == "clip":
            role = "vision"
        elif "mtp" in low or "dspark" in low:
            role = "support"
        models.append({"name": name, "path": first, "dir": os.path.dirname(first), "size": g["size"],
                       "parts": len(g["parts"]), "nparts": g["n"], "files": sorted(g["parts"]),
                       "quant": (meta.get("ftype") or (q.group(1).upper() if q else "")),
                       "role": role, "mtime": int(st.st_mtime), "meta": meta, "kind": "gguf"})
    if newcache != cache:
        save_cache(newcache)
    return models


def strata_info():
    for root in CFG.get("strata_roots", []):
        root = X(root)
        cur = os.path.join(root, "terminal", "current")
        tdir = None
        if os.path.exists(os.path.join(cur, "serve", "server.py")):
            tdir = os.path.realpath(cur)
        else:
            cands = sorted(glob.glob(os.path.join(root, "terminal", "*", "serve", "server.py")))
            if cands:
                tdir = os.path.dirname(os.path.dirname(cands[-1]))
        if not tdir:
            continue
        py = sorted(glob.glob(os.path.join(tdir, "python", "bin", "python3.*")))
        py = [p for p in py if not p.endswith("-config")]
        eng = sorted(glob.glob(os.path.join(root, "components", "engine", "*")))
        configs = []
        for c in sorted(glob.glob(os.path.join(root, "install", "*.json"))):
            try:
                j = json.load(open(c))
            except Exception:
                continue
            if "args" not in j or "exe" not in j:
                continue
            files = [a for a in j["args"] if isinstance(a, str) and a.endswith(".gguf")]
            size = 0
            for f in files:
                try:
                    size += os.path.getsize(f)
                except Exception:
                    pass
            a = j["args"]

            def av(k):
                return a[a.index(k) + 1] if k in a and a.index(k) + 1 < len(a) else None
            configs.append({"name": j.get("model_name") or os.path.basename(c)[:-5], "path": c, "size": size,
                            "files": files, "port": j.get("port"), "gpu": j.get("gpu"),
                            "ctx": av("--max-context"), "kv": av("--kv"), "vision": "--vision" in a,
                            "kind": "strata", "role": "model", "dir": os.path.dirname(c),
                            "quant": (QUANT_RE.search(j.get("model_name", "")) or [None, ""])[1].upper() if QUANT_RE.search(j.get("model_name", "")) else "",
                            "mtime": int(os.path.getmtime(c)), "parts": 1, "nparts": 1, "meta": {"arch": "strata"}})
        return {"installed": True, "root": root, "dir": tdir, "python": py[0] if py else "",
                "version": rd(os.path.join(tdir, "VERSION")).strip(),
                "engine": os.path.basename(eng[-1]) if eng else "", "configs": configs}
    return {"installed": False, "configs": []}


def ds4_info():
    builds = []
    for d in CFG.get("ds4_dirs", []):
        d = X(d)
        if not os.path.isdir(d):
            continue
        b = os.path.join(d, "ds4-server")
        ent = {"dir": d, "built": os.access(b, os.X_OK), "rev": "", "remote": "", "date": "", "dirty": False}
        if os.path.isdir(os.path.join(d, ".git")):
            ent["rev"] = sh(["git", "-C", d, "rev-parse", "--short", "HEAD"], 4).strip()
            ent["remote"] = sh(["git", "-C", d, "remote", "get-url", "origin"], 4).strip()
            ent["date"] = sh(["git", "-C", d, "log", "-1", "--format=%cs"], 4).strip()
            ent["subject"] = sh(["git", "-C", d, "log", "-1", "--format=%s"], 4).strip()[:90]
        if ent["built"]:
            ent["bin_mtime"] = int(os.path.getmtime(b))
        ent["fork"] = "0xsufi/ds4" in ent["remote"].lower()
        builds.append(ent)
    usable = [b for b in builds if b["built"]]
    pick = next((b for b in usable if b["fork"]), usable[0] if usable else None)
    return {"installed": bool(pick), "builds": builds, "dir": pick["dir"] if pick else "",
            "rev": pick["rev"] if pick else "", "fork": bool(pick and pick["fork"]),
            "remote": pick["remote"] if pick else ""}


def jev_info():
    """Jev (System One) checkouts: a Python package served from its own virtualenv, plus its checkpoints."""
    outs, ckpts, seen = [], [], set()
    for d in CFG.get("jev_dirs", []):
        d = os.path.realpath(X(d))
        if d in seen or not os.path.isfile(os.path.join(d, "jev", "server.py")):
            continue
        seen.add(d)
        py = os.path.join(d, ".venv", "bin", "python")
        ent = {"dir": d, "python": py if os.access(py, os.X_OK) else "", "rev": "", "date": "", "torch": "", "cuda": None,
               "base": "", "managed": "labctl" in d}
        if os.path.isdir(os.path.join(d, ".git")):
            ent["rev"] = sh(["git", "-C", d, "rev-parse", "--short", "HEAD"], 4).strip()
            ent["date"] = sh(["git", "-C", d, "log", "-1", "--format=%cs"], 4).strip()
        for v in glob.glob(os.path.join(d, ".venv", "lib", "python*", "site-packages", "torch", "version.py")):
            m = re.search(r"__version__\s*=\s*['\"]([^'\"]+)", rd(v))
            ent["torch"] = m.group(1) if m else ""
        try:
            ent["cuda"] = json.load(open(os.path.join(d, ".labctl-jev.json"))).get("cuda")
        except Exception:
            pass
        base = os.path.join(d, "models", "Qwen3.5-0.8B-Base")
        if os.path.isfile(os.path.join(base, "config.json")):
            ent["base"] = base
        ent["ready"] = bool(ent["python"] and ent["torch"] and ent["base"])
        outs.append(ent)
        for hj in sorted(glob.glob(os.path.join(d, "checkpoints", "*", "jev_head.json"))):
            cd = os.path.dirname(hj)
            files = sorted(f for f in glob.glob(os.path.join(cd, "*")) if os.path.isfile(f))
            if not os.path.isfile(os.path.join(cd, "adapter_model.safetensors")) or not os.path.isfile(os.path.join(cd, "head.pt")):
                continue
            meta = {"arch": "jev", "title": "Jev System One checkpoint (adapter + head on Qwen3.5-0.8B-Base)"}
            try:
                j = json.load(open(hj))
                meta["step"] = j.get("step")
                meta["types"] = j.get("types")
                meta["agree"] = (((j.get("val") or {}).get("official") or {}).get("overall"))
            except Exception:
                pass
            ckpts.append({"name": os.path.basename(cd), "path": cd, "dir": cd, "files": files, "size": sum(os.path.getsize(f) for f in files),
                          "kind": "jev", "role": "model", "quant": "", "mtime": int(os.path.getmtime(hj)), "parts": 1, "nparts": 1, "meta": meta})
    pick = next((e for e in outs if e["ready"]), None)
    out = {"installed": bool(pick), "checkouts": outs, "checkpoints": ckpts}
    if pick:
        out.update({k: pick[k] for k in ("dir", "python", "rev", "date", "torch", "cuda", "base", "managed")})
    names = set()
    out["checkpoints"] = [c for c in ckpts if not (c["name"] in names or names.add(c["name"]))]
    return out


_ver_cache = {}


def llama_info():
    for b in CFG.get("llama_bins", []):
        b = X(b)
        if os.access(b, os.X_OK):
            if b not in _ver_cache:
                env = dict(os.environ, LD_LIBRARY_PATH=os.path.dirname(b) + ":" + os.environ.get("LD_LIBRARY_PATH", ""))
                try:
                    r = subprocess.run([b, "--version"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=8, env=env)
                    m = re.search(r"version:\s*(.+)", r.stdout.decode("utf-8", "replace"))
                    _ver_cache[b] = m.group(1).strip() if m else ""
                except Exception:
                    _ver_cache[b] = ""
            return {"installed": True, "bin": b, "version": _ver_cache[b],
                    "bin_mtime": int(os.path.getmtime(b))}
    return {"installed": False}


def inventory():
    cpus, sockets, cores = [], set(), set()
    phys = core = None
    for line in rd("/proc/cpuinfo").splitlines():
        k, _, v = line.partition(":")
        k, v = k.strip(), v.strip()
        if k == "model name" and v not in cpus:
            cpus.append(v)
        elif k == "physical id":
            phys = v
            sockets.add(v)
        elif k == "core id":
            cores.add((phys, v))
    if not cpus:
        out = sh("lscpu")
        cpus = list(dict.fromkeys(re.findall(r"Model name:\s+(.+)", out)))
        m = re.search(r"Socket\(s\):\s+(\d+)", out)
        sockets = set(range(int(m.group(1)))) if m else {0}
    osr = dict(re.findall(r'^(\w+)="?([^"\n]*)"?$', rd("/etc/os-release"), re.M))
    ifs = []
    for n in phys_ifaces():
        ip = re.search(r"inet (\S+)", sh(["ip", "-4", "-o", "addr", "show", "dev", n], 3))
        ifs.append({"name": n, "mac": rd("/sys/class/net/%s/address" % n).strip(),
                    "speed": int(num(rd("/sys/class/net/%s/speed" % n)) or 0),
                    "ip": ip.group(1).split("/")[0] if ip else "",
                    "wifi": os.path.exists("/sys/class/net/%s/wireless" % n)})
    strata = strata_info()
    jev = jev_info()
    models = scan_models()
    spaths = {f for c in strata["configs"] for f in c.get("files", [])}
    for m in models:
        m["rt"] = ["strata-file"] if (set(m["files"]) & spaths) else []
    return {
        "t": "inv", "ts": time.time(), "hostname": socket.gethostname(), "kernel": os.uname().release,
        "arch": os.uname().machine, "os": osr.get("PRETTY_NAME", ""), "cpu": " + ".join(cpus) or "?",
        "sockets": max(len(sockets), 1), "cores": len(cores) or NCPU, "threads": NCPU,
        "product": (rd("/sys/class/dmi/id/product_name").strip() or rd("/sys/class/dmi/id/board_name").strip()),
        "board": rd("/sys/class/dmi/id/board_name").strip(), "boot": int(BOOT), "ifaces": ifs, "net": net_inventory(), "storage": storage_inventory(), "cpuinfo": cpu_inventory(), "home": HOME,
        "user": os.environ.get("USER", ""),
        "sudo": have_sudo(),
        "nvcc": bool(sh("command -v nvcc || ls /usr/local/cuda/bin/nvcc 2>/dev/null").strip()),
        "runtimes": {"llamacpp": llama_info(), "ds4": ds4_info(), "strata": strata,
                     "jev": {k: v for k, v in jev.items() if k != "checkpoints"},
                     "ollama": {"installed": bool(sh("command -v ollama").strip())},
                     "docker": {"installed": HAVE_DOCKER}},
        "models": models + strata["configs"] + jev["checkpoints"],
    }


# ───────────────────────── main loop ─────────────────────────
def inv_loop():
    while True:
        try:
            emit(inventory())
        except Exception as e:
            emit({"t": "err", "where": "inv", "msg": repr(e)})
        time.sleep(float(CFG.get("inv_interval", 90)))


def slow_loop():
    global GPU_APPS
    while True:
        t0 = time.time()
        try:
            if HAVE_NVSMI:
                GPU_APPS = gpu_apps()
            procs, serving = scan_procs()
            deps = deployments(serving, GPU_APPS)
            ports = listen_ports()
            managed = set()
            for d in deps:
                managed.update(d["pids"])
            want = {d["spec"].get("port") for d in deps if d["spec"].get("port")}
            for s in serving:
                s["managed"] = s["pid"] in managed or (s.get("unit") or "").startswith("labctl-")
                if s["port"] and not s["managed"]:
                    want.add(s["port"])
                h = HEALTH.get(s["port"])
                s["health"] = h[0] if h else "?"
                s["served"] = (h[1] or (JEV_NAMES if s["rt"] == "jev" and h[0] == "up" else [])) if h else []
                s["vram"] = sum(a["mem"] for a in GPU_APPS if a["pid"] == s["pid"])
            HEALTH_PORTS.clear()
            HEALTH_PORTS.update(want)
            emit({"t": "slow", "ts": time.time(), "disks": disks(), "procs": procs,
                  "serving": [s for s in serving if not s["managed"]], "deps": deps,
                  "ports": ports, "gpu_apps": GPU_APPS, "docker": docker_ps(), "nets": net_ifstats(), "rtt": dict(RTT),
                  "io": io_stats(), "psi": io_pressure(), "iotop": io_top(),
                  "users": len(set(sh("who", 3).split("\n")) - {""})})
        except Exception as e:
            emit({"t": "err", "where": "slow", "msg": repr(e)})
        time.sleep(max(0.5, 4.0 - (time.time() - t0)))


def main():
    os.makedirs(os.path.join(LABDIR, "deployments"), exist_ok=True)
    os.makedirs(os.path.join(LABDIR, "logs"), exist_ok=True)
    if HAVE_NVSMI:
        threading.Thread(target=gpu_loop, daemon=True).start()
    threading.Thread(target=health_loop, daemon=True).start()
    threading.Thread(target=ping_loop, daemon=True).start()
    threading.Thread(target=power_loop, daemon=True).start()
    cpu_sample(); net_sample(); io_sample()
    threading.Thread(target=inv_loop, daemon=True).start()
    time.sleep(0.6)
    threading.Thread(target=slow_loop, daemon=True).start()
    while True:
        t0 = time.time()
        try:
            cpu, cores = cpu_sample()
            rx, tx = net_sample()
            ior, iow = io_sample()
            la = rd("/proc/loadavg").split()[:3]
            fq = cpu_freq()
            extra = sched_sample()
            extra.update(cpw=CPU_PW["w"] if time.time() - CPU_PW.get("ts", 0) < 6 else None, cpk=CPU_PW["pk"], freq=fq[0], fmx=fq[1])
            emit({"t": "fast", "ts": t0, "cpu": cpu, "cores": cores, "mem": mem_sample(),
                  "load": [float(x) for x in la] if la else [], "rx": round(rx), "tx": round(tx),
                  "ior": round(ior), "iow": round(iow), "temp": cpu_temp(),
                  "gpus": [GPU[k] for k in sorted(GPU)], **extra})
        except Exception as e:
            emit({"t": "err", "where": "fast", "msg": repr(e)})
        time.sleep(max(0.05, INTERVAL - (time.time() - t0)))


if __name__ == "__main__":
    main()
