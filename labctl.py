#!/usr/bin/env python3
"""LAB//CONTROL — homelab network operations console (backend).

Stdlib only.  Talks to every node over SSH (nothing installed remotely except
files under ~/.labctl), streams telemetry to the browser over SSE and runs
deploy / migrate / transfer / build operations as tracked tasks.
"""
import base64
import collections
import copy
import hmac
import http.server
import json
import mimetypes
import os
import queue
import re
import select
import shlex
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid

import gateway

ROOT = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(ROOT, "web")
STATE_DIR = os.path.join(ROOT, "state")
CFG_PATH = os.environ.get("LABCTL_CONFIG", os.path.join(ROOT, "lab.json"))
AGENT_PATH = os.path.join(ROOT, "agent.py")
CTL_DIR = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "labctl-ssh")
os.makedirs(STATE_DIR, exist_ok=True)
os.makedirs(CTL_DIR, mode=0o700, exist_ok=True)

LOCK = threading.RLock()
CFG = {}
HOSTS = {}            # id -> Host
TASKS = collections.OrderedDict()
EVENTS = collections.deque(maxlen=400)
ALERTS = {}
HIST_LEN = 300

PREAMBLE = (
    'export PATH="$HOME/.local/bin:/usr/local/cuda/bin:$PATH"\n'
    'export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"\n'
    'export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}"\n'
)
SSH_OPTS = ["-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", "-o", "ControlMaster=auto",
            "-o", "ControlPath=%s/%%C" % CTL_DIR, "-o", "ControlPersist=300",
            "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3", "-o", "Compression=no"]
q = shlex.quote


# ════════════════════════════ config ════════════════════════════
def load_cfg():
    global CFG
    with open(CFG_PATH) as f:
        CFG = json.load(f)
    return CFG


def host_cfg(hid):
    for h in CFG["hosts"]:
        if h["id"] == hid:
            d = dict(CFG.get("defaults", {}))
            d.update(h)
            return d
    raise KeyError(hid)


# ════════════════════════════ SSE hub ════════════════════════════
class Hub:
    def __init__(self):
        self.subs = set()
        self.lock = threading.Lock()

    def subscribe(self):
        qu = queue.Queue(maxsize=2000)
        with self.lock:
            self.subs.add(qu)
        return qu

    def unsubscribe(self, qu):
        with self.lock:
            self.subs.discard(qu)

    def publish(self, ev, data):
        msg = ("event: %s\ndata: %s\n\n" % (ev, json.dumps(data, separators=(",", ":")))).encode()
        with self.lock:
            dead = []
            for qu in self.subs:
                try:
                    qu.put_nowait(msg)
                except queue.Full:
                    dead.append(qu)
            for qu in dead:
                self.subs.discard(qu)


HUB = Hub()


REQ = threading.local()               # .via — which client issued the request being handled (set per POST)


def log_event(level, host, msg):
    via = getattr(REQ, "via", None)
    if via:
        msg = "%s · via %s" % (msg, via.upper())
    ev = {"ts": time.time(), "level": level, "host": host, "msg": msg}
    with LOCK:
        EVENTS.append(ev)
    try:
        with open(os.path.join(STATE_DIR, "events.jsonl"), "a") as f:
            f.write(json.dumps(ev) + "\n")
    except Exception:
        pass
    HUB.publish("event", ev)


# ════════════════════════════ node addresses ════════════════════════════
# lab.json names each node (ssh "user@name", addr).  DHCP leases, a new NIC or a stale /etc/hosts entry can move a node
# away from both.  The console keeps what it last saw working in state/addrs.json:
#   route — what ssh connects to when the configured name no longer leads to the node
#   addr  — the node's LAN address, used for display, the balancer, peer pings and link tests
#   macs, hostname — what is used to find the node again and to check it is the same machine
ADDRS_PATH = os.path.join(STATE_DIR, "addrs.json")
ADDRS = {}
ADDR_LOCK = threading.Lock()
SWEEP = {"t": 0.0}
UNREACHABLE = re.compile(r"No route to host|Connection timed out|timed out during banner|Connection refused|Could not resolve|"
                         r"Name or service not known|Network is unreachable|Host is down|Temporary failure in name resolution", re.I)


def save_addrs():
    try:
        tmp = ADDRS_PATH + ".tmp"
        json.dump(ADDRS, open(tmp, "w"), indent=1)
        os.replace(tmp, ADDRS_PATH)
    except Exception:
        pass


def ssh_parts(hid):
    """(user, configured host) from the node's ssh target, or (None, None) for the local machine."""
    t = host_cfg(hid).get("ssh")
    if not t:
        return None, None
    user, _, host = t.rpartition("@")
    return user or None, host


def ssh_argv(hid):
    """ssh + options + destination for a node, following the route found last time it moved."""
    user, name = ssh_parts(hid)
    if not name:
        return None
    route = (ADDRS.get(hid) or {}).get("route")
    if not route or route == name:
        return ["ssh"] + SSH_OPTS + [host_cfg(hid)["ssh"]]
    # Same host key check as before: verify against the key stored for the configured name.
    return ["ssh"] + SSH_OPTS + ["-o", "HostKeyAlias=" + name, ("%s@%s" % (user, route)) if user else route]


def live_addr(hid):
    return (ADDRS.get(hid) or {}).get("addr") or host_cfg(hid).get("addr") or ""


def node_ips(inv):
    """IPv4 addresses on the node's physical and default-route interfaces (no tunnels, bridges or link-local)."""
    net = (inv or {}).get("net") or {}
    out = []
    for i in sorted(net.get("ifaces") or [], key=lambda i: not i.get("default")):
        if i.get("kind") == "tunnel" and not i.get("default"):
            continue
        for ip in i.get("ips") or []:
            ip = ip.split("/")[0]
            if not ip.startswith(("169.254.", "127.")) and ip not in out:
                out.append(ip)
    return out


def learn_addr(hid, inv):
    """Called with every inventory: keep the node's address in step with what it actually has."""
    ips = node_ips(inv)
    if not ips:
        return
    cfg_addr = host_cfg(hid).get("addr") or ""
    with ADDR_LOCK:
        rec = dict(ADDRS.get(hid) or {})
        cur = rec.get("addr") or cfg_addr
        route = rec.get("route")
        if cur in ips:
            new = cur                                   # still owned — never flap between a node's several addresses
        elif cfg_addr in ips:
            new = cfg_addr
        elif route in ips:
            new = route
        else:
            new = ips[0]
        macs = sorted({i["mac"] for i in ((inv.get("net") or {}).get("ifaces") or [])
                       if i.get("mac") and i.get("kind") != "tunnel" and i["mac"] != "00:00:00:00:00:00"})
        rec.update(addr=None if new == cfg_addr else new, ips=ips, macs=macs or rec.get("macs") or [],
                   hostname=inv.get("hostname") or rec.get("hostname"), seen=time.time())
        rec = {k: v for k, v in rec.items() if v not in (None, "", [])}
        changed = new != cur
        ADDRS[hid] = rec
        save_addrs()
    if changed:
        log_event("warn", hid, "ADDRESS CHANGED — %s → %s" % (cur or "?", new))
        on_addr_change(hid)


def on_addr_change(hid):
    """Peers ping by address and the balancer dials by address: bring both up to date."""
    HUB.publish("reload", {})
    gw_configure()
    for o, h in list(HOSTS.items()):
        if o != hid and h.online:
            h.restart()                                 # agents get the new peer list on their next start


def discover(hid):
    """Places the node could be now, most likely first."""
    user, name = ssh_parts(hid)
    rec = ADDRS.get(hid) or {}
    cands = [name, rec.get("route"), rec.get("addr"), host_cfg(hid).get("addr")]
    for n in {rec.get("hostname"), name, hid} - {None}:
        if "." in n and not n.endswith(".local"):
            continue
        rc, out, _ = run_local(["getent", "hosts", n if n.endswith(".local") else n + ".local"], 4)
        cands += [l.split()[0] for l in out.splitlines() if l.strip() and "." in l.split()[0]]
    macs = {m.lower() for m in (rec.get("macs") or []) + ([HOSTS[hid].mac] if hid in HOSTS and HOSTS[hid].mac else [])}
    if macs:
        neigh = lan_neighbours(sweep=True)
        cands += [ip for ip, mac in neigh if mac in macs]
    seen, out = set(), []
    for c in cands:
        if c and c not in seen:
            seen.add(c)
            out.append(c)
    return out


def run_local(argv, timeout):
    try:
        p = subprocess.run(argv, capture_output=True, timeout=timeout)
        return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")
    except Exception as e:
        return 1, "", str(e)


def lan_neighbours(sweep=False):
    """(ip, mac) pairs on the console machine's LAN; optionally ping the subnet first so the table is complete."""
    if sweep and time.time() - SWEEP["t"] > 60:
        SWEEP["t"] = time.time()
        rc, out, _ = run_local(["ip", "-4", "route", "show", "default"], 3)
        m = re.search(r"dev (\S+)", out)
        if m:
            rc, out, _ = run_local(["ip", "-4", "-o", "addr", "show", "dev", m.group(1)], 3)
            for cidr in re.findall(r"inet (\d+\.\d+\.\d+\.\d+/\d+)", out):
                try:
                    import ipaddress
                    net = ipaddress.ip_network(cidr, strict=False)
                except ValueError:
                    continue
                if net.prefixlen < 22:                  # do not sweep anything bigger than 1024 addresses
                    continue
                run_local(["bash", "-c", "for ip in %s; do ping -n -c1 -W1 $ip >/dev/null 2>&1 & done; wait"
                           % " ".join(str(a) for a in net.hosts())], 15)
    rc, out, _ = run_local(["ip", "-4", "neigh", "show"], 3)
    return [(f[0], f[f.index("lladdr") + 1].lower()) for f in (l.split() for l in out.splitlines()) if "lladdr" in f]


def relocate(hid):
    """The node stopped answering where we looked. Find it and check it is the same machine; returns the new route or None."""
    user, name = ssh_parts(hid)
    if not name:
        return None
    rec = ADDRS.get(hid) or {}
    want = rec.get("hostname") or ((HOSTS[hid].inv or {}).get("hostname") if hid in HOSTS else None)
    for cand in discover(hid):
        argv = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=3", "-o", "StrictHostKeyChecking=yes",
                "-o", "HostKeyAlias=" + name, ("%s@%s" % (user, cand)) if user else cand, "hostname"]
        rc, out, err = run_local(argv, 8)
        got = out.strip()
        if rc == 0 and got and (not want or got == want):
            if cand == (rec.get("route") or name):
                return None                             # it was reachable where we already look — not a move
            with ADDR_LOCK:
                r = dict(ADDRS.get(hid) or {})
                if cand == name:
                    r.pop("route", None)
                else:
                    r["route"] = cand
                ADDRS[hid] = r
                save_addrs()
            log_event("ok", hid, "NODE FOUND at %s (hostname %s, host key verified)" % (cand, got))
            return cand
    return None


# ════════════════════════════ remote exec ════════════════════════════
def popen_script(hid, script, stdin_data=False, **kw):
    """Run a bash script on a host (script is sent on stdin)."""
    ssh = ssh_argv(hid)
    argv = ["bash", "-s"] if not ssh else ssh + ["bash -s"]
    p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=kw.pop("stderr", subprocess.PIPE), **kw)
    try:
        p.stdin.write((PREAMBLE + script + "\n").encode())
        p.stdin.close()
    except BrokenPipeError:
        pass
    p.stdin = None
    return p


def popen_cmd(hid, cmd, **kw):
    """Run a single shell command string on a host, leaving stdin/stdout for data."""
    ssh = ssh_argv(hid)
    argv = ["bash", "-c", cmd] if not ssh else ssh + [cmd]
    return subprocess.Popen(argv, **kw)


def run(hid, script, timeout=30):
    p = popen_script(hid, script)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        out, err = p.communicate()
        return 124, out.decode("utf-8", "replace"), err.decode("utf-8", "replace") + "\n[labctl] timed out"
    return p.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def put_file(path, content, mode="644"):
    """Shell snippet that writes content to path on the remote side."""
    b = base64.b64encode(content.encode()).decode()
    return 'mkdir -p "$(dirname %s)" && echo %s | base64 -d > %s && chmod %s %s\n' % (path, b, path, mode, path)


# ════════════════════════════ host collectors ════════════════════════════
TREND_LEN = 720                    # one point a minute: 12 hours
TREND_PATH = os.path.join(STATE_DIR, "trend.json")
try:
    TREND0 = json.load(open(TREND_PATH))
except Exception:
    TREND0 = {}


def trend_saver():
    while True:
        time.sleep(60)
        try:
            tmp = TREND_PATH + ".tmp"
            json.dump({hid: list(h.trend) for hid, h in list(HOSTS.items())}, open(tmp, "w"))
            os.replace(tmp, TREND_PATH)
        except Exception:
            pass


class Host:
    def __init__(self, hid):
        self.id = hid
        self.online = False
        self.last = 0.0
        self.since = 0.0
        self.inv = None
        self.fast = None
        self.slow = None
        self.err = ""
        self.hist = collections.deque(maxlen=HIST_LEN)
        self.proc = None
        self.stop = False
        self.gen = 0
        self.mac = ""
        self.acc = []                 # samples of the current minute
        self.acc_t = time.time()
        self.trend = collections.deque(TREND0.get(hid, []), maxlen=TREND_LEN)
        threading.Thread(target=self.loop, daemon=True, name="col-" + hid).start()

    def agent_cfg(self):
        c = host_cfg(self.id)
        d = {k: c.get(k) for k in ("scan_dirs", "scan_depth", "llama_bins", "ds4_dirs", "strata_roots", "jev_dirs") if c.get(k) is not None}
        rdir = c.get("runtime_dir", "~/.labctl/runtimes").rstrip("/")
        d["llama_bins"] = [rdir + "/llama.cpp/build/bin/llama-server"] + [b for b in d.get("llama_bins", []) if not b.startswith(rdir)]
        if rdir + "/ds4" not in d.get("ds4_dirs", []):
            d["ds4_dirs"] = d.get("ds4_dirs", []) + [rdir + "/ds4"]
        if rdir + "/jev-ai" not in d.get("jev_dirs", []):
            d["jev_dirs"] = d.get("jev_dirs", []) + [rdir + "/jev-ai"]
        mdir = c.get("model_dir")
        if mdir and mdir not in d.get("scan_dirs", []):
            d["scan_dirs"] = [mdir] + d.get("scan_dirs", [])
        d["peers"] = {h["id"]: live_addr(h["id"]) for h in CFG["hosts"] if h["id"] != self.id and live_addr(h["id"])}
        return d

    def loop(self):
        while not self.stop:
            gen = self.gen
            try:
                c = host_cfg(self.id)
            except KeyError:
                return
            cfgjson = json.dumps(self.agent_cfg())
            try:
                if c.get("ssh"):
                    argv = ssh_argv(self.id) + ["python3 -u - " + q(cfgjson)]
                    p = subprocess.Popen(argv, stdin=open(AGENT_PATH, "rb"), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                else:
                    p = subprocess.Popen([sys.executable, "-u", AGENT_PATH, cfgjson], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                self.proc = p
                for raw in p.stdout:
                    if self.stop or self.gen != gen:
                        break
                    try:
                        o = json.loads(raw)
                    except Exception:
                        continue
                    self.ingest(o)
                try:
                    p.kill()
                except Exception:
                    pass
                err = (p.stderr.read() or b"").decode("utf-8", "replace").strip()[-300:]
                self.err = err
            except Exception as e:
                self.err = repr(e)
            if self.gen != gen:
                continue                      # deliberate agent restart (rescan) — not an outage
            if c.get("ssh") and UNREACHABLE.search(self.err or "") and relocate(self.id):
                continue                      # found at a new address — reconnect there straight away
            if self.online:
                self.online = False
                log_event("crit", self.id, "LINK LOST — node unreachable" + (": " + self.err.splitlines()[-1] if self.err else ""))
                HUB.publish("host", {"host": self.id, "online": False, "err": self.err})
            time.sleep(5)

    def roll(self, now):
        """Fold the last minute of samples into one trend point."""
        a, self.acc, self.acc_t = self.acc, [], now
        if not a:
            return
        n = float(len(a))

        def avg(i):
            v = [x[i] for x in a if x[i] is not None]
            return round(sum(v) / len(v), 1) if v else None
        pt = [int(now), avg(0), avg(1), avg(2), avg(3), avg(4), round(sum(x[5] for x in a) / n), round(sum(x[6] for x in a) / n), a[-1][7]]
        self.trend.append(pt)
        HUB.publish("trend", {"host": self.id, "pt": pt})

    def restart(self):
        self.gen += 1
        try:
            if self.proc:
                self.proc.kill()
        except Exception:
            pass

    def ingest(self, o):
        t = o.get("t")
        now = time.time()
        self.last = now
        if not self.online:
            self.online = True
            self.since = now
            log_event("ok", self.id, "UPLINK ESTABLISHED")
            HUB.publish("host", {"host": self.id, "online": True})
        if t == "fast":
            self.fast = o
            m = o["mem"]
            gp = sum((g.get("pw") or 0) for g in o["gpus"])
            self.hist.append([round(o["ts"]), o["cpu"], round(100 * (1 - m["avail"] / max(m["total"], 1)), 1),
                              o["rx"], o["tx"], o.get("temp"), round(gp),
                              [g.get("u") for g in o["gpus"]],
                              [round(100 * g["mu"] / g["mt"], 1) if g.get("mt") and g.get("mu") is not None else None for g in o["gpus"]],
                              [g.get("temp") for g in o["gpus"]], o.get("ior", 0), o.get("iow", 0), o.get("cpw"), (o.get("load") or [0])[0]])
            self.acc.append((o["cpu"], o.get("cpw"), gp, (o.get("load") or [0])[0], 100 * (1 - m["avail"] / max(m["total"], 1)),
                             o.get("ior", 0) + o.get("iow", 0), o["rx"] + o["tx"], len(o.get("cores") or [])))
            if now - self.acc_t >= 60:
                self.roll(now)
            HUB.publish("fast", {"host": self.id, "d": o})
        elif t == "slow":
            self.slow = o
            HUB.publish("slow", {"host": self.id, "d": o})
        elif t == "inv":
            self.inv = o
            learn_addr(self.id, o)
            for i in o.get("ifaces", []):
                if not i.get("wifi") and i.get("mac"):
                    self.mac = i["mac"]
            save_macs()
            HUB.publish("inv", {"host": self.id, "d": o, "models": merged_models()})
        elif t == "err":
            self.err = "%s: %s" % (o.get("where"), o.get("msg"))

    def snapshot(self):
        stale = self.online and time.time() - self.last > 12
        return {"online": self.online and not stale, "last": self.last, "since": self.since, "inv": self.inv,
                "fast": self.fast, "slow": self.slow, "hist": list(self.hist), "err": self.err, "mac": self.mac,
                "trend": list(self.trend)}


def save_macs():
    try:
        p = os.path.join(STATE_DIR, "macs.json")
        cur = {}
        if os.path.exists(p):
            cur = json.load(open(p))
        new = dict(cur)
        for h in HOSTS.values():
            if h.mac:
                new[h.id] = h.mac
        if new != cur:
            json.dump(new, open(p, "w"))
    except Exception:
        pass


def start_hosts():
    try:
        ADDRS.update(json.load(open(ADDRS_PATH)))
    except Exception:
        pass
    macs = {}
    try:
        macs = json.load(open(os.path.join(STATE_DIR, "macs.json")))
    except Exception:
        pass
    ids = [h["id"] for h in CFG["hosts"]]
    with LOCK:
        for hid in list(HOSTS):
            if hid not in ids:
                HOSTS[hid].stop = True
                HOSTS[hid].restart()
                del HOSTS[hid]
        for hid in ids:
            if hid in HOSTS:
                HOSTS[hid].restart()
            else:
                HOSTS[hid] = Host(hid)
                HOSTS[hid].mac = macs.get(hid, "")


# ════════════════════════════ model catalogue ════════════════════════════
DS4_ARCH = ("deepseek4", "deepseek41", "qwen4", "glm5", "deepseek")


def runtimes_for(m):
    if m.get("kind") == "strata":
        return ["strata"]
    if m.get("kind") == "jev":
        return ["jev"]
    if m.get("role") != "model" or "strata-file" in (m.get("rt") or []):
        return []
    arch = (m.get("meta") or {}).get("arch", "")
    if arch.startswith(DS4_ARCH):
        return ["ds4"]
    return ["llamacpp"]


def merged_models():
    out = {}
    with LOCK:
        hosts = list(HOSTS.items())
    for hid, h in hosts:
        if not h.inv:
            continue
        for m in h.inv.get("models", []):
            key = "%s|%s|%d" % (m["kind"], m["name"], m["size"])
            e = out.get(key)
            if not e:
                e = out[key] = {"key": key, "name": m["name"], "kind": m["kind"], "size": m["size"],
                                "quant": m.get("quant", ""), "role": m.get("role", "model"),
                                "meta": m.get("meta") or {}, "runtimes": runtimes_for(m),
                                "nparts": m.get("nparts", 1), "parts": m.get("parts", 1),
                                "ctx": m.get("ctx"), "vision": m.get("vision"), "loc": {}}
                if "strata-file" in (m.get("rt") or []):
                    e["role"] = "strata-weights"
            e["loc"][hid] = {"path": m["path"], "files": m.get("files") or [m["path"]], "dir": m.get("dir", ""),
                             "online": h.online}
    return sorted(out.values(), key=lambda e: (e["role"] != "model", -e["size"]))


# ════════════════════════════ tasks ════════════════════════════
class Cancelled(Exception):
    pass


class Task:
    def __init__(self, kind, title, host=None, meta=None):
        self.id = uuid.uuid4().hex[:10]
        self.kind, self.title, self.host = kind, title, host
        self.meta = meta or {}
        self.status = "running"
        self.step = ""
        self.progress = None
        self.detail = ""
        self.log = collections.deque(maxlen=500)
        self.started = time.time()
        self.ended = None
        self.cancel = threading.Event()
        self.procs = []
        self._last_pub = 0.0
        with LOCK:
            TASKS[self.id] = self
            while len(TASKS) > 60:
                k = next(iter(TASKS))
                if TASKS[k].status == "running":
                    break
                TASKS.pop(k)

    def to_json(self, with_log=False):
        d = {"id": self.id, "kind": self.kind, "title": self.title, "host": self.host, "status": self.status,
             "step": self.step, "progress": self.progress, "detail": self.detail, "started": self.started,
             "ended": self.ended, "meta": self.meta, "tail": list(self.log)[-6:]}
        if with_log:
            d["log"] = list(self.log)
        return d

    def pub(self, force=False):
        now = time.time()
        if force or now - self._last_pub > 0.3:
            self._last_pub = now
            HUB.publish("task", self.to_json())

    def say(self, line):
        for l in str(line).splitlines():
            self.log.append(l[-400:])
        self.pub()

    def set(self, step=None, progress=-1, detail=None):
        if step is not None:
            self.step = step
            self.log.append("» " + step)
        if progress != -1:
            self.progress = progress
        if detail is not None:
            self.detail = detail
        self.pub(step is not None)

    def check(self):
        if self.cancel.is_set():
            raise Cancelled()

    def sh(self, hid, script, timeout=3600, ok=(0,), on_line=None):
        """Run a script on a host, streaming output into the task log."""
        self.check()
        p = popen_script(hid, script, stderr=subprocess.STDOUT)
        self.procs.append(p)
        out = []
        t0 = time.time()
        fd = p.stdout.fileno()
        buf = b""
        while True:
            if self.cancel.is_set():
                p.kill()
                raise Cancelled()
            if time.time() - t0 > timeout:
                p.kill()
                raise RuntimeError("timed out after %ds" % timeout)
            r, _, _ = select.select([fd], [], [], 0.5)
            if not r:
                if p.poll() is not None:
                    break
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            buf += chunk
            *lines, buf = re.split(rb"[\r\n]", buf)
            for l in lines:
                s = l.decode("utf-8", "replace").rstrip()
                if s:
                    out.append(s)
                    self.say(s)
                    if on_line:
                        on_line(s)
        p.wait()
        if buf.strip():
            s = buf.decode("utf-8", "replace").strip()
            out.append(s)
            self.say(s)
        if ok is not None and p.returncode not in ok:
            why = next((l for l in out if re.search(r"(?i)\b(fatal|error)\b\s*:?\s*\S", l) and "Error 1" not in l and "Error 2" not in l), out[-1] if out else "")
            if "Unsupported gpu architecture" in why:
                why += " — the CUDA toolkit on this node is too old for its GPU (needs CUDA 12.8+ for RTX 50-series)"
            raise RuntimeError("exit %d: %s" % (p.returncode, why.strip()[:260]))
        return p.returncode, "\n".join(out)


def spawn_task(kind, title, host, fn, meta=None):
    t = Task(kind, title, host, meta)

    def runner():
        try:
            fn(t)
            t.status = "done"
            t.progress = 1.0
            log_event("ok", host, "%s — COMPLETE" % title)
        except Cancelled:
            t.status = "cancelled"
            t.say("[cancelled by operator]")
            log_event("warn", host, "%s — ABORTED" % title)
        except Exception as e:
            t.status = "failed"
            t.detail = str(e)[:300]
            t.say("ERROR: %s" % e)
            log_event("crit", host, "%s — FAILED: %s" % (title, str(e)[:160]))
        finally:
            for p in t.procs:
                try:
                    p.kill()
                except Exception:
                    pass
            t.ended = time.time()
            t.pub(True)

    threading.Thread(target=runner, daemon=True, name="task-" + t.id).start()
    return t


# ════════════════════════════ transfer ════════════════════════════
def fmt_bytes(n):
    for u in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or u == "TB":
            return ("%.1f %s" % (n, u)) if u != "B" else "%d B" % n
        n /= 1024.0


def transfer_file(task, src, dst, src_path, dst_path, size, done_before=0, total=None):
    """Relay a file src-host -> dst-host through the controller, resumable."""
    total = total or size
    part = dst_path + ".part"
    rc, out, _ = run(dst, 'mkdir -p %s; if [ -f %s ]; then echo FULL $(stat -c %%s %s); elif [ -f %s ]; then echo PART $(stat -c %%s %s); else echo NONE 0; fi; df -PB1 %s | tail -1 | awk \'{print "FREE", $4}\''
                     % (q(os.path.dirname(dst_path)), q(dst_path), q(dst_path), q(part), q(part), q(os.path.dirname(dst_path))))
    kind, have, free = "NONE", 0, 0
    for l in out.splitlines():
        f = l.split()
        if len(f) == 2 and f[0] in ("FULL", "PART", "NONE"):
            kind, have = f[0], int(f[1])
        elif len(f) == 2 and f[0] == "FREE":
            free = int(f[1])
    if rc != 0:
        raise RuntimeError("cannot prepare %s on %s" % (os.path.dirname(dst_path), dst))
    if kind == "FULL" and have == size:
        task.say("already present on %s: %s" % (dst, dst_path))
        return
    off = have if (kind == "PART" and have <= size) else 0
    if kind == "FULL":
        off = 0
    need = size - off
    if free and free < need + 2 * 2 ** 30:
        raise RuntimeError("not enough space on %s: need %s, free %s" % (dst, fmt_bytes(need), fmt_bytes(free)))
    if off:
        task.say("resuming at %s" % fmt_bytes(off))
    reader = popen_cmd(src, "tail -c +%d %s" % (off + 1, q(src_path)), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    writer = popen_cmd(dst, "cat %s %s" % (">>" if off else ">", q(part)), stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    task.procs += [reader, writer]
    sent = off
    t_last, b_last, rate = time.time(), sent, 0.0
    try:
        while True:
            if task.cancel.is_set():
                raise Cancelled()
            chunk = reader.stdout.read1(4 << 20)
            if not chunk:
                break
            writer.stdin.write(chunk)
            sent += len(chunk)
            now = time.time()
            if now - t_last >= 0.5:
                inst = (sent - b_last) / (now - t_last)
                rate = inst if not rate else rate * 0.7 + inst * 0.3
                t_last, b_last = now, sent
                eta = (total - done_before - sent) / rate if rate > 0 else 0
                task.set(progress=(done_before + sent) / max(total, 1),
                         detail="%s / %s · %s/s · ETA %s" % (fmt_bytes(done_before + sent), fmt_bytes(total), fmt_bytes(rate),
                                                               time.strftime("%H:%M:%S", time.gmtime(max(eta, 0)))))
        writer.stdin.close()
        wrc = writer.wait(timeout=120)
        rrc = reader.wait(timeout=30)
    finally:
        for p in (reader, writer):
            if p.poll() is None:
                p.kill()
    if rrc != 0 or wrc != 0:
        raise RuntimeError("transfer pipe failed (read rc=%s, write rc=%s): %s" %
                           (rrc, wrc, (reader.stderr.read() + writer.stderr.read()).decode("utf-8", "replace")[-200:]))
    rc, out, err = run(dst, '[ "$(stat -c %%s %s)" = "%d" ] && mv -f %s %s && echo OK' % (q(part), size, q(part), q(dst_path)))
    if "OK" not in out:
        raise RuntimeError("size mismatch after transfer of %s" % os.path.basename(dst_path))


# ════════════════════════════ runtimes ════════════════════════════
def ds4_managed_dir(hid):
    return host_cfg(hid).get("runtime_dir", "~/.labctl/runtimes").rstrip("/") + "/ds4"


def install_ds4(task, hid):
    c = host_cfg(hid)
    h = HOSTS[hid]
    inv = h.inv or {}
    repo, branch = CFG.get("ds4_repo", "https://github.com/0xSufi/ds4"), CFG.get("ds4_branch", "main")
    d = ds4_managed_dir(hid)
    target = c.get("ds4_make", "cuda-generic")
    task.set("SYNC %s @ %s" % (repo.replace("https://github.com/", ""), branch), None)
    task.sh(hid, 'set -e\nD=%s; D="${D/#\\~/$HOME}"\nmkdir -p "$(dirname "$D")"\n'
                 'if [ -d "$D/.git" ]; then git -C "$D" remote set-url origin %s; git -C "$D" fetch --depth 1 origin %s 2>&1; git -C "$D" reset --hard FETCH_HEAD;\n'
                 'else git clone --depth 1 -b %s %s "$D" 2>&1; fi\ngit -C "$D" log -1 --format="HEAD %%h %%cs %%s"' % (q(d), q(repo), q(branch), q(branch), q(repo)),
            timeout=600)
    if inv.get("nvcc"):
        task.set("BUILD make %s  (nvcc — several minutes)" % target, None)
        task.sh(hid, 'set -e\nD=%s; D="${D/#\\~/$HOME}"; cd "$D"\nJ=$(( $(nproc) > 16 ? 16 : $(nproc) ))\nmake -j$J %s 2>&1 | grep -vE "^\\s*$" \n test -x ./ds4-server && ./ds4-server --help >/dev/null 2>&1; ls -la ds4-server' % (q(d), q(target)),
                timeout=3600)
    else:
        donor = find_donor(hid, "ds4")
        if not donor:
            raise RuntimeError("no CUDA toolkit (nvcc) on %s and no same-architecture donor node online" % hid)
        task.say("no CUDA toolkit on %s — transplanting a build from %s (same architecture)" % (hid, donor))
        dd = ds4_managed_dir(donor)
        rc, out, _ = run(donor, 'D=%s; D="${D/#\\~/$HOME}"; test -x "$D/ds4-server" && git -C "$D" rev-parse --short HEAD' % q(dd))
        rc2, out2, _ = run(hid, 'D=%s; D="${D/#\\~/$HOME}"; git -C "$D" rev-parse --short HEAD' % q(d))
        if rc != 0 or out.strip() != out2.strip():
            task.set("BUILD on donor %s" % donor, None)
            install_ds4(task, donor)
        transplant(task, donor, hid, dd, d, "ds4 ds4-server ds4-bench ds4-eval ds4-agent", "ds4-server", "lib")
        task.sh(hid, 'D=%s; D="${D/#\\~/$HOME}"; cd "$D" && LD_LIBRARY_PATH="$D/lib" ./ds4-server --help >/dev/null && echo "binary OK on $(hostname)"' % q(d), timeout=60)
    HOSTS[hid].restart()
    task.set("RUNTIME READY", 1.0)


CPU_FLAGS = "avx avx2 fma f16c bmi2 avx_vnni avx512f avx512bw avx512vl avx512_vnni avx512_bf16 avx512_vbmi sve"


def find_donor(hid, rt="ds4"):
    """Same-architecture node with a CUDA toolkit; prefer one with the same GPU model and an existing managed build."""
    inv = HOSTS[hid].inv or {}
    mine = {g["name"] for g in (HOSTS[hid].fast or {}).get("gpus", [])}
    best, score = None, -1
    for oid, oh in HOSTS.items():
        oi = oh.inv or {}
        if oid == hid or not oh.online or oi.get("arch") != inv.get("arch") or not oi.get("nvcc"):
            continue
        theirs = {g["name"] for g in (oh.fast or {}).get("gpus", [])}
        info = (oi.get("runtimes") or {}).get(rt) or {}
        managed = "labctl" in (info.get("dir") or info.get("bin") or "")
        sc = (4 if mine & theirs else 0) + (2 if managed else 0)
        if mine and not (mine & theirs):
            sc -= 1                               # different GPU generation: kernels may not match
        if sc > score:
            best, score = oid, sc
    return best


def transplant(task, donor, hid, donor_dir, dst_dir, items, probe, libdir):
    """Copy a built runtime (plus the CUDA runtime libraries it links) donor -> hid."""
    task.set("TRANSPLANT binaries + CUDA runtime  %s → %s" % (donor.upper(), hid.upper()), None)
    fl = "grep -m1 -E '^(flags|Features)' /proc/cpuinfo"
    df, tf = set(run(donor, fl)[1].split()), set(run(hid, fl)[1].split())
    missing = [f for f in CPU_FLAGS.split() if f in df and f not in tf]
    if missing:
        raise RuntimeError("%s CPU lacks %s that the %s build uses — cannot transplant" % (hid, ", ".join(missing), donor))
    pack = ('set -e; D=%s; D="${D/#\\~/$HOME}"; cd "$D"; rm -rf .labctl-lib; mkdir -p .labctl-lib; '
            'ldd %s | awk \'/cudart|cublas|cufft|curand|cusolver|cusparse|nvrtc|nvJitLink|libgomp/ && $3 ~ /^\\// {print $3}\' | xargs -r -I{} cp -L {} .labctl-lib/; '
            'tar cf - %s .labctl-lib 2>/dev/null') % (q(donor_dir), q(probe), items)
    unpack = ('D=%s; D="${D/#\\~/$HOME}"; mkdir -p "$D" && cd "$D" && tar xf - && mkdir -p %s && cp -a .labctl-lib/. %s/ && rm -rf .labctl-lib && echo "received $(du -sh . | cut -f1) on $(hostname)"'
              % (q(dst_dir), q(libdir), q(libdir)))
    rd_ = popen_cmd(donor, pack, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    wr = popen_cmd(hid, unpack, stdin=rd_.stdout, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    task.procs += [rd_, wr]
    out = wr.communicate(timeout=3600)[0].decode("utf-8", "replace")
    rd_.wait(timeout=60)
    task.say(out)
    if wr.returncode != 0 or rd_.returncode != 0:
        raise RuntimeError("transplant failed: " + rd_.stderr.read().decode("utf-8", "replace")[-200:])


def jev_managed_dir(hid):
    return host_cfg(hid).get("runtime_dir", "~/.labctl/runtimes").rstrip("/") + "/jev-ai"


def jev_info(hid):
    return ((HOSTS[hid].inv or {}).get("runtimes") or {}).get("jev") or {}


def install_jev(task, hid):
    """Jev has no public repo: copy the package, backbone and checkpoints from a node that serves it,
    then build its Python environment on the target (uv, Python 3.12, PyTorch)."""
    inv = HOSTS[hid].inv or {}
    cur = jev_info(hid)
    co = next((c for c in cur.get("checkouts", []) if c.get("managed")), None) or next(iter(cur.get("checkouts", [])), None)
    d = co["dir"] if co else jev_managed_dir(hid)
    if not co or not co.get("base"):
        donor = next((o for o, oh in HOSTS.items() if o != hid and oh.online and jev_info(o).get("installed")), None)
        if not donor:
            raise RuntimeError("no online node has a Jev checkout to copy from — set jev_dirs in CONFIG on the node that holds jev-ai")
        dd = jev_info(donor)["dir"]
        rc, out, _ = run(donor, 'cd %s && du -sbc jev pyproject.toml README.md models/Qwen3.5-0.8B-Base models/tiktoken checkpoints 2>/dev/null | tail -1 | cut -f1' % q(dd))
        size = int(out.strip() or 0) if out.strip().isdigit() else 0
        task.set("COPY Jev package + backbone  %s → %s  (%s)" % (donor.upper(), hid.upper(), fmt_bytes(size)), None)
        pack = ("cd %s && tar cf - --exclude=__pycache__ --exclude=.cache jev pyproject.toml README.md models/Qwen3.5-0.8B-Base "
                "$( [ -d models/tiktoken ] && echo models/tiktoken ) checkpoints") % q(dd)
        unpack = 'D=%s; D="${D/#\\~/$HOME}"; mkdir -p "$D" && cd "$D" && tar xf - && echo "received $(du -sh . | cut -f1) in $D on $(hostname)"' % q(d)
        rd_ = popen_cmd(donor, pack, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        wr = popen_cmd(hid, unpack, stdin=rd_.stdout, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        task.procs += [rd_, wr]
        out = wr.communicate(timeout=7200)[0].decode("utf-8", "replace")
        rd_.wait(timeout=60)
        task.say(out.strip())
        if wr.returncode != 0 or rd_.returncode != 0:
            raise RuntimeError("copy failed: " + (rd_.stderr.read().decode("utf-8", "replace") or out)[-240:])
        task.check()
    # The package's own "[gpu]" extra does not resolve (its Triton pin conflicts with its PyTorch pin), so the
    # environment is reproduced from one that is known to work: the exact versions of a same-architecture node.
    twin = next((o for o, oh in HOSTS.items() if o != hid and oh.online and jev_info(o).get("installed")
                 and (oh.inv or {}).get("arch") == inv.get("arch")), None)
    reqs, index = "", ""
    if twin:
        rc, out, _ = run(twin, 'UV=$(command -v uv || echo "$HOME/.local/bin/uv"); "$UV" pip freeze --python %s 2>/dev/null' % q(jev_info(twin)["python"]), timeout=60)
        lines = [l.strip() for l in out.splitlines() if re.match(r"^[A-Za-z0-9_.\-]+==[A-Za-z0-9_.+!\-]+$", l.strip()) and not l.startswith("jev-repro")]
        if rc == 0 and any(l.startswith("torch==") for l in lines):
            reqs = "\n".join(lines)
            m = re.search(r"^torch==[^+\n]+\+(cu\d+|cpu)$", reqs, re.M)
            index = "https://download.pytorch.org/whl/" + m.group(1) if m else ""
            task.say("reproducing the environment of %s: %d pinned packages (%s)" % (HOSTS_LABEL(twin), len(lines), next(l for l in lines if l.startswith("torch=="))))
    task.set("BUILD Python environment (PyTorch) on %s" % hid.upper(), None)
    if reqs:
        install = ('cat > .labctl-requirements.txt <<\'REQ\'\n%s\nREQ\n'
                   '"$UV" pip install --python .venv/bin/python --no-deps -r .labctl-requirements.txt %s 2>&1 | { grep -vE "^ *(Downloading|Downloaded|Building|Built|Prepared) " || true; } | tail -25\n'
                   '"$UV" pip install --python .venv/bin/python --no-deps -e . 2>&1 | tail -3\n'
                   % (reqs, ("--extra-index-url %s --index-strategy unsafe-best-match" % q(index)) if index else ""))
    else:
        task.say("no same-architecture node to copy versions from — resolving from the package's own requirements (no GPU kernels)")
        install = '"$UV" pip install --python .venv/bin/python -e . 2>&1 | { grep -vE "^ *(Downloading|Downloaded|Building|Built|Prepared) " || true; } | tail -25\n'
    task.sh(hid, 'set -eo pipefail\nD=%s; D="${D/#\\~/$HOME}"; cd "$D"\n'
                 'UV=$(command -v uv || true); [ -z "$UV" ] && [ -x "$HOME/.local/bin/uv" ] && UV="$HOME/.local/bin/uv"\n'
                 'if [ -z "$UV" ]; then echo "error: uv is not installed on $(hostname) — install it (https://docs.astral.sh/uv/) and retry"; exit 3; fi\n'
                 'export UV_CACHE_DIR="$(dirname "$D")/.uv-cache" UV_LINK_MODE=hardlink\n'      # keep wheels off a full root disk, next to the venv
                 '[ -x .venv/bin/python ] || "$UV" venv --python 3.12 .venv 2>&1 | tail -2\n'
                 '%s'
                 '.venv/bin/python - <<PY\n'
                 'import json, torch, jev.server\n'
                 'ok = bool(torch.cuda.is_available())\n'
                 'json.dump({"cuda": ok, "torch": torch.__version__}, open(".labctl-jev.json", "w"))\n'
                 'print("torch", torch.__version__, "- GPU usable" if ok else "- CPU only on this node")\n'
                 'PY\n'
                 'du -sh .venv | cut -f1 | sed "s/^/environment size: /"'
            % (q(d), install), timeout=3600)
    HOSTS[hid].restart()
    task.set("RUNTIME READY", 1.0)


def llama_managed_dir(hid):
    return host_cfg(hid).get("runtime_dir", "~/.labctl/runtimes").rstrip("/") + "/llama.cpp"


def install_llamacpp(task, hid):
    c = host_cfg(hid)
    inv = HOSTS[hid].inv or {}
    r = llama_managed_dir(hid)
    srcs = c.get("llama_src") or ["~/toshi-lab/third_party/llama.cpp", "~/Desktop/monorepo/llama.cpp", "~/llama.cpp"]
    repo = CFG.get("llama_repo", "https://github.com/ggml-org/llama.cpp")
    if not inv.get("nvcc"):
        donor = find_donor(hid, "llamacpp")
        if donor:
            task.say("no CUDA toolkit on %s — transplanting a build from %s" % (hid, donor))
            dd = llama_managed_dir(donor)
            rc, _, _ = run(donor, 'D=%s; D="${D/#\\~/$HOME}"; test -x "$D/build/bin/llama-server"' % q(dd))
            if rc != 0:
                task.set("BUILD on donor %s" % donor.upper(), None)
                install_llamacpp(task, donor)
            transplant(task, donor, hid, dd + "/build/bin", r + "/build/bin", ".", "llama-server", ".")
            task.sh(hid, 'D=%s; D="${D/#\\~/$HOME}"; cd "$D/build/bin" && LD_LIBRARY_PATH="$PWD" ./llama-server --version 2>&1 | tail -2' % q(r), timeout=60)
            HOSTS[hid].restart()
            task.set("RUNTIME READY", 1.0)
            return
        task.say("no CUDA toolkit and no donor node — building CPU-only")
    task.set("CONFIGURE llama.cpp (%s)" % ("CUDA" if inv.get("nvcc") else "CPU"), None)

    def prog(line):
        m = re.match(r"^\[\s*(\d+)%\]", line)
        if m:
            task.progress = int(m.group(1)) / 100.0
    task.sh(hid, 'set -e\nR=%s; R="${R/#\\~/$HOME}"; mkdir -p "$R"\nSRC=""\nfor d in %s; do d="${d/#\\~/$HOME}"; [ -f "$d/CMakeLists.txt" ] && SRC="$d" && break; done\n'
                 'if [ -z "$SRC" ]; then SRC="$R/src"; if [ -d "$SRC/.git" ]; then git -C "$SRC" pull --depth 1 2>&1 | tail -1; else git clone --depth 1 %s "$SRC" 2>&1 | tail -2; fi; fi\n'
                 'echo "source: $SRC @ $(git -C "$SRC" log -1 --format="%%h %%cs" 2>/dev/null)"\n'
                 'cmake -S "$SRC" -B "$R/build" -DCMAKE_BUILD_TYPE=Release -DGGML_CUDA=%s -DGGML_NATIVE=ON -DLLAMA_CURL=OFF -DLLAMA_BUILD_TESTS=OFF 2>&1 | grep -vE "^-- (Looking|Performing|Check|Detecting|Found Thr)" | tail -25\n'
                 'J=$(( $(nproc) > 48 ? 48 : $(nproc) ))\necho "building llama-server with $J jobs"\n'
                 'cmake --build "$R/build" --target llama-server -j $J 2>&1 | grep -E "^\\[|rror|FAILED" \n'
                 'cd "$R/build/bin" && LD_LIBRARY_PATH="$PWD" ./llama-server --version 2>&1 | tail -2; ls -la llama-server'
            % (q(r), " ".join(q(x) for x in srcs), q(repo), "ON" if inv.get("nvcc") else "OFF"), timeout=5400, on_line=prog)
    HOSTS[hid].restart()
    task.set("RUNTIME READY", 1.0)


def ensure_runtime(task, hid, rt):
    info = ((HOSTS[hid].inv or {}).get("runtimes") or {}).get(rt) or {}
    if rt == "ds4":
        if not info.get("fork"):
            task.say("ds4 fork (%s) not installed on %s — installing" % (CFG.get("ds4_repo"), hid))
            install_ds4(task, hid)
            deadline = time.time() + 60
            while time.time() < deadline:
                info = ((HOSTS[hid].inv or {}).get("runtimes") or {}).get("ds4") or {}
                if info.get("fork") and HOSTS[hid].inv.get("ts", 0) > task.started:
                    break
                time.sleep(1)
        if not info.get("installed"):
            raise RuntimeError("ds4 runtime unavailable on %s" % hid)
    elif rt == "jev" and not info.get("installed"):
        task.say("Jev is not installed on %s — copying it from a node that has it and building its environment" % hid)
        install_jev(task, hid)
        deadline = time.time() + 90
        while time.time() < deadline:
            info = jev_info(hid)
            if info.get("installed") and HOSTS[hid].inv.get("ts", 0) > task.started:
                break
            time.sleep(1)
        if not info.get("installed"):
            raise RuntimeError("Jev runtime unavailable on %s" % hid)
    elif rt == "llamacpp" and not info.get("installed"):
        task.say("llama.cpp not installed on %s — building it" % hid)
        install_llamacpp(task, hid)
        deadline = time.time() + 60
        while time.time() < deadline:
            info = ((HOSTS[hid].inv or {}).get("runtimes") or {}).get("llamacpp") or {}
            if info.get("installed") and HOSTS[hid].inv.get("ts", 0) > task.started:
                break
            time.sleep(1)
        if not info.get("installed"):
            raise RuntimeError("llama.cpp runtime unavailable on %s" % hid)
    elif not info.get("installed"):
        names = {"llamacpp": "llama.cpp (llama-server)", "strata": "Strata", "jev": "Jev"}
        raise RuntimeError("%s is not installed on %s — set its path in CONFIG or install it first" % (names.get(rt, rt), hid))
    return info


# ════════════════════════════ deployments ════════════════════════════
SCHEMAS = {
    "llamacpp": {"label": "llama.cpp", "port": 8100, "fields": [
        {"k": "ctx", "label": "CONTEXT TOKENS", "type": "int", "default": 8192, "min": 512},
        {"k": "ngl", "label": "GPU LAYERS (-ngl)", "type": "int", "default": 999, "min": 0},
        {"k": "parallel", "label": "PARALLEL SLOTS", "type": "int", "default": 1, "min": 1, "max": 64},
        {"k": "threads", "label": "CPU THREADS (0=auto)", "type": "int", "default": 0, "min": 0},
        {"k": "mmproj", "label": "VISION PROJECTOR", "type": "vision", "default": ""},
        {"k": "jinja", "label": "JINJA CHAT TEMPLATE", "type": "bool", "default": True},
        {"k": "metrics", "label": "PROMETHEUS /metrics", "type": "bool", "default": True},
    ]},
    "ds4": {"label": "ds4 · 0xSufi fork", "port": 8000, "fields": [
        {"k": "ctx", "label": "CONTEXT TOKENS", "type": "int", "default": 100000, "min": 1024},
        {"k": "backend", "label": "BACKEND", "type": "enum", "options": ["auto", "cuda", "cpu"], "default": "auto"},
        {"k": "ssd_streaming", "label": "SSD STREAMING (model > memory)", "type": "bool", "default": False},
        {"k": "mtp", "label": "MTP SPECULATION", "type": "bool", "default": False},
        {"k": "tensor_parallel", "label": "CUDA TENSOR-PARALLEL (even multi-GPU)", "type": "bool", "default": False},
        {"k": "vision", "label": "VISION ENCODER", "type": "vision", "default": ""},
        {"k": "batched_session", "label": "BATCHED SESSIONS (0=off)", "type": "int", "default": 0, "min": 0, "max": 64},
        {"k": "tokens", "label": "DEFAULT MAX OUTPUT (0=engine)", "type": "int", "default": 0, "min": 0},
        {"k": "power", "label": "GPU DUTY CYCLE %", "type": "int", "default": 100, "min": 1, "max": 100},
        {"k": "kv_disk_mb", "label": "DISK KV CACHE MB (0=off)", "type": "int", "default": 0, "min": 0},
        {"k": "cors", "label": "CORS HEADERS", "type": "bool", "default": False},
    ]},
    "jev": {"label": "Jev · System One", "port": 8000, "fields": [
        {"k": "device", "label": "DEVICE", "type": "enum", "options": ["auto", "cuda", "cpu"], "default": "auto"},
        {"k": "gpu_pct", "label": "GPU MEMORY CAP %", "type": "int", "default": 25, "min": 5, "max": 100},
        {"k": "api_keys", "label": "API KEYS (comma-separated, blank = any key)", "type": "str", "default": ""},
    ]},
    "strata": {"label": "Strata", "port": 8080, "fields": [
        {"k": "parallel", "label": "PARALLEL REQUESTS (0=config)", "type": "int", "default": 0, "min": 0, "max": 8},
        {"k": "lazy", "label": "LAZY LOAD (weights on first request)", "type": "bool", "default": False},
        {"k": "idle_unload", "label": "IDLE UNLOAD SECONDS (0=never)", "type": "int", "default": 0, "min": 0},
        {"k": "api_key", "label": "API KEY (blank=none)", "type": "str", "default": ""},
        {"k": "override_gpu", "label": "OVERRIDE GPU SET FROM CONFIG", "type": "bool", "default": False},
    ]},
}
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,48}$")


def slug(s):
    s = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    return s[:30].strip("-") or "model"


def build_launch(hid, spec):
    """Returns (argv, env, cwd) for a deployment spec on a host."""
    inv = HOSTS[hid].inv or {}
    rts = inv.get("runtimes", {})
    home = inv.get("home", "~")
    rt = spec["runtime"]
    o = spec.get("opts", {})
    gpus = spec.get("gpus")
    ngpu = len((HOSTS[hid].fast or {}).get("gpus", []))
    env = {"CUDA_DEVICE_ORDER": "PCI_BUS_ID"}
    env.update(spec.get("env") or {})
    path = spec["model"]["path"]
    bind, port = spec.get("bind", "0.0.0.0"), int(spec["port"])
    gpu_sel = gpus is not None and ngpu > 0 and sorted(gpus) != list(range(ngpu))
    if rt == "llamacpp":
        b = rts["llamacpp"]["bin"]
        cmd = [b, "-m", path, "--host", bind, "--port", str(port), "-c", str(int(o.get("ctx", 8192))),
               "-ngl", str(0 if gpus == [] else int(o.get("ngl", 999))), "--parallel", str(int(o.get("parallel", 1))),
               "--alias", spec["name"]]
        if int(o.get("threads", 0) or 0) > 0:
            cmd += ["-t", str(int(o["threads"]))]
        if o.get("mmproj"):
            cmd += ["--mmproj", o["mmproj"]]
        if o.get("jinja", True):
            cmd += ["--jinja"]
        if o.get("metrics", True):
            cmd += ["--metrics"]
        env["LD_LIBRARY_PATH"] = os.path.dirname(b)
        if gpu_sel or gpus == []:
            env["CUDA_VISIBLE_DEVICES"] = ",".join(str(g) for g in gpus)
        cwd = os.path.dirname(b)
    elif rt == "ds4":
        d = rts["ds4"].get("dir") or ds4_managed_dir(hid).replace("~", home, 1)
        cmd = [d + "/ds4-server", "-m", path, "--host", bind, "--port", str(port), "--ctx", str(int(o.get("ctx", 100000)))]
        be = o.get("backend", "auto")
        if gpus == []:
            be = "cpu"
        if be in ("cuda", "cpu"):
            cmd += ["--" + be]
        if o.get("ssd_streaming"):
            cmd += ["--ssd-streaming"]
        if o.get("mtp"):
            cmd += ["--mtp"]
        if o.get("vision"):
            cmd += ["--vision", o["vision"]]
        if int(o.get("batched_session", 0) or 0) > 0:
            cmd += ["--batched-session", str(int(o["batched_session"]))]
        if int(o.get("tokens", 0) or 0) > 0:
            cmd += ["--tokens", str(int(o["tokens"]))]
        if int(o.get("power", 100) or 100) < 100:
            cmd += ["--power", str(int(o["power"]))]
        if int(o.get("kv_disk_mb", 0) or 0) > 0:
            cmd += ["--kv-disk-dir", "%s/.labctl/kv/%s" % (home, spec["id"]), "--kv-disk-space-mb", str(int(o["kv_disk_mb"]))]
        if o.get("cors"):
            cmd += ["--cors"]
        if gpus and len(gpus) > 1:
            cmd += ["--gpu-devices", ",".join(str(g) for g in gpus)]
            if o.get("tensor_parallel"):
                cmd += ["--cuda-tensor-parallel"]
        elif gpu_sel and gpus:
            env["CUDA_VISIBLE_DEVICES"] = str(gpus[0])
        env["LD_LIBRARY_PATH"] = d + "/lib"
        cwd = d
    elif rt == "strata":
        s = rts["strata"]
        cmd = [s["python"], s["dir"] + "/serve/server.py", "--engine", "strata", "--config", path,
               "--port", str(port), "--host", bind]
        if int(o.get("parallel", 0) or 0) > 0:
            cmd += ["--parallel", str(int(o["parallel"]))]
        if o.get("lazy"):
            cmd += ["--lazy"]
        if int(o.get("idle_unload", 0) or 0) > 0:
            cmd += ["--idle-unload", str(int(o["idle_unload"]))]
        if o.get("api_key"):
            cmd += ["--api-key", o["api_key"]]
        if o.get("override_gpu") and gpus:
            cmd += ["--gpu", ",".join(str(g) for g in gpus)]
        if s.get("engine"):                       # engine package lives beside this Strata root, not in ~/.local/share
            env.setdefault("STRATA_COMPONENTS_DIR", s["root"] + "/components")
        cwd = s["dir"]
    elif rt == "jev":
        j = dict(rts.get("jev") or {})
        if not j.get("dir"):                          # not installed yet: where the install will put it
            j["dir"] = jev_managed_dir(hid).replace("~", home, 1)
        j.setdefault("python", j["dir"] + "/.venv/bin/python")
        j["base"] = j.get("base") or j["dir"] + "/models/Qwen3.5-0.8B-Base"
        dev = o.get("device", "auto")
        if gpus == [] or ngpu == 0 or j.get("cuda") is False:
            dev = "cpu"
        elif dev == "auto":
            dev = "cuda"
        cmd = [j["python"], "-m", "jev.server", "--base", j["base"], "--checkpoint", path, "--host", bind, "--port", str(port), "--device", dev]
        if dev == "cuda":
            cmd += ["--gpu-fraction", "%.2f" % (min(max(int(o.get("gpu_pct", 25) or 25), 5), 100) / 100.0)]
            if gpus and ngpu > 1:
                env["CUDA_VISIBLE_DEVICES"] = str(gpus[0])      # one request at a time on one GPU
        if (o.get("api_keys") or "").strip():
            env["JEV_API_KEYS"] = ",".join(k.strip() for k in o["api_keys"].split(",") if k.strip())
        cwd = j["dir"]
    else:
        raise RuntimeError("unknown runtime %s" % rt)
    extra = (spec.get("extra") or "").strip()
    if extra:
        cmd += shlex.split(extra)
    return cmd, env, cwd


def unit_files(hid, spec):
    home = (HOSTS[hid].inv or {}).get("home", "/home/" + ((HOSTS[hid].inv or {}).get("user") or "binyu"))
    cmd, env, cwd = build_launch(hid, spec)
    did = spec["id"]
    lines = ["#!/bin/bash", "# generated by labctl — %s" % spec["name"]]
    for k, v in env.items():
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", k):
            raise RuntimeError("bad env name %r" % k)
        lines.append("export %s=%s" % (k, q(str(v))))
    lines.append("cd %s" % q(cwd))
    lines.append("echo \"[labctl] $(date -Is) launching on $(hostname)\"")
    lines.append("printf '%s\\n' " + q("$ " + " ".join(q(c) for c in cmd)))
    lines.append("exec " + " ".join(q(c) for c in cmd))
    script = "\n".join(lines) + "\n"
    unit = ("[Unit]\nDescription=labctl: %s (%s)\n\n[Service]\nType=simple\nExecStart=/bin/bash %s/.labctl/deployments/%s.sh\n"
            "Restart=%s\nRestartSec=8\nStandardOutput=append:%s/.labctl/logs/%s.log\nStandardError=inherit\n"
            "TimeoutStopSec=45\nKillMode=control-group\n\n[Install]\nWantedBy=default.target\n"
            % (re.sub(r"[^\w .:/-]", "", spec["name"]), spec["runtime"], home, did,
               "on-failure" if spec.get("restart", True) else "no", home, did))
    spec = dict(spec, cmd=" ".join(q(c) for c in cmd))
    s = "set -e\nmkdir -p ~/.labctl/deployments ~/.labctl/logs ~/.config/systemd/user\n"
    s += put_file("~/.labctl/deployments/%s.sh" % did, script, "755")
    s += put_file("~/.config/systemd/user/labctl-%s.service" % did, unit)
    s += put_file("~/.labctl/deployments/%s.json" % did, json.dumps(spec, indent=1))
    s += "systemctl --user daemon-reload\n"
    return s, spec


def find_dep(hid, did):
    slow = HOSTS[hid].slow or {}
    for d in slow.get("deps", []):
        if d["spec"]["id"] == did:
            return d
    return None


def used_ports(hid):
    slow = HOSTS[hid].slow or {}
    ports = {int(p) for p in (slow.get("ports") or {})}
    return ports


def wait_online(task, hid, did, timeout=3600):
    task.set("AWAITING ENGINE — loading weights", None)
    t0 = time.time()
    seen_ts = (HOSTS[hid].slow or {}).get("ts", 0)
    last_tail = 0.0
    while time.time() - t0 < timeout:
        task.check()
        time.sleep(1.0)
        slow = HOSTS[hid].slow or {}
        if slow.get("ts", 0) <= seen_ts:
            continue
        d = find_dep(hid, did)
        if d:
            if d["state"] == "online":
                task.say("engine online on :%s — serving %s" % (d["spec"]["port"], ", ".join(x for x in d.get("served", []) if x) or d["spec"]["name"]))
                return True
            if (d["state"] in ("failed", "stopped") and time.time() - t0 > 6) or d.get("restarts", 0) >= 2:
                rc, sig, _ = run(hid, "journalctl --user -u labctl-%s.service -n 12 --no-pager -o cat 2>/dev/null | grep -o 'status=[0-9]*/[A-Z0-9]*' | tail -1" % did)
                rc, out, _ = run(hid, "systemctl --user stop labctl-%s.service 2>/dev/null; tail -n 220 ~/.labctl/logs/%s.log" % (did, did))
                task.say("\n".join(out.splitlines()[-25:]))
                why, best = "", 0
                for l in out.splitlines():
                    if "[labctl]" in l or l.startswith(("warning:", "#")) or "sysdeps" in l:
                        continue
                    sc = 2 if re.search(r"(?i)\berror\b\s*:\s*\S", l) else 1 if re.search(r"(?i)\b(error|failed|cannot|can't|unable|not found|out of memory|unsupported|no such file|does not match|mismatch|invalid|denied|refus\w+|too (large|small|many)|missing|already in use)\b", l) else 0
                    if sc and sc >= best:
                        why, best = l.strip()[:200], sc
                if not why:                      # no recognisable error line: the engine's last words are the best clue
                    said = [l.strip() for l in out.splitlines() if l.strip() and "[labctl]" not in l and not l.startswith("$ ")]
                    cut = max((i for i, l in enumerate(out.splitlines()) if "[labctl]" in l), default=-1)
                    last = [l.strip() for l in out.splitlines()[cut + 1:] if l.strip() and not l.startswith("$ ")]
                    why = (last or said or [""])[-1][:200]
                sig = sig.strip()
                hints = {"ILL": "illegal instruction — this binary was built for a different CPU; rebuild the runtime on this node (node ≡ → RUNTIMES)",
                         "EXEC": "runtime binary could not be executed", "KILL": "killed (out of memory?)", "SEGV": "segmentation fault"}
                hint = next((v for k, v in hints.items() if sig.endswith("/" + k)), "")
                if best < 2 and hint:
                    why = hint
                raise RuntimeError("engine %s (%s%s) — stopped. %s" % ("crash-looped" if d.get("restarts") else "exited", d.get("result") or d["active"],
                                                                         " " + sig if sig else "", why))
        if time.time() - last_tail > 5:
            last_tail = time.time()
            rc, out, _ = run(hid, "tail -n 1 ~/.labctl/logs/%s.log | cut -c1-200" % did, timeout=8)
            if out.strip():
                task.set(detail=out.strip()[-160:])
    task.say("still loading after %ds — leaving it running" % timeout)
    return False


def resolve_model(task, hid, model, key=None):
    """Make sure model files exist on host; returns the path there."""
    cat = {m["key"]: m for m in merged_models()}
    m = cat.get(key or model.get("key") or "")
    if not m:
        return model["path"]            # explicit path given by operator
    if hid in m["loc"]:
        return m["loc"][hid]["path"]
    if m["kind"] == "strata":
        raise RuntimeError("Strata profile '%s' is bound to its node (%s) — Strata packs are not relocatable from here"
                           % (m["name"], ", ".join(m["loc"])))
    src = next((h for h in m["loc"] if HOSTS[h].online), None)
    if not src:
        raise RuntimeError("no online node holds %s" % m["name"])
    if m["kind"] == "jev":                 # a checkpoint is a small directory; it lives inside the node's Jev checkout
        cdir = jev_info(hid)["dir"] + "/checkpoints/" + m["name"]
        files = m["loc"][src]["files"]
        rc, out, _ = run(src, "stat -c %s " + " ".join(q(f) for f in files))
        sizes = [int(x) for x in out.split()] if rc == 0 else [0] * len(files)
        task.set("TRANSFER checkpoint %s  %s → %s  (%s)" % (m["name"], src.upper(), hid.upper(), fmt_bytes(sum(sizes))), 0.0)
        done = 0
        for f, sz in zip(files, sizes):
            transfer_file(task, src, hid, f, cdir + "/" + os.path.basename(f), sz, done_before=done, total=sum(sizes))
            done += sz
        HOSTS[hid].restart()
        return cdir
    mdir = host_cfg(hid).get("model_dir", "~/labctl/models")
    rc, out, _ = run(hid, 'D=%s; D="${D/#\\~/$HOME}"; mkdir -p "$D" && echo "$D"' % q(mdir))
    mdir = out.strip().splitlines()[-1] if out.strip() else mdir
    files = m["loc"][src]["files"]
    rc, out, _ = run(src, "stat -c %s " + " ".join(q(f) for f in files))
    sizes = [int(x) for x in out.split()] if rc == 0 else [m["size"]]
    total = sum(sizes)
    task.set("TRANSFER %s  %s → %s  (%s)" % (m["name"], src.upper(), hid.upper(), fmt_bytes(total)), 0.0)
    done = 0
    for f, sz in zip(files, sizes):
        transfer_file(task, src, hid, f, mdir + "/" + os.path.basename(f), sz, done_before=done, total=total)
        done += sz
    HOSTS[hid].restart()               # rescan catalogue
    return mdir + "/" + os.path.basename(m["loc"][src]["files"][0])


def resolve_aux(task, hid, path, src_host):
    """Companion file (mmproj / vision encoder): copy if it lives on another node."""
    if not path or not src_host or src_host == hid:
        return path
    rc, out, _ = run(src_host, "stat -c %%s %s" % q(path))
    if rc != 0:
        raise RuntimeError("companion file missing on %s: %s" % (src_host, path))
    mdir = host_cfg(hid).get("model_dir", "~/labctl/models")
    rc, o2, _ = run(hid, 'D=%s; D="${D/#\\~/$HOME}"; mkdir -p "$D" && echo "$D"' % q(mdir))
    mdir = o2.strip().splitlines()[-1]
    dst = mdir + "/" + os.path.basename(path)
    task.set("TRANSFER companion %s" % os.path.basename(path), 0.0)
    transfer_file(task, src_host, hid, path, dst, int(out.split()[0]))
    return dst


def do_deploy(task, hid, spec, start=True):
    h = HOSTS[hid]
    if not h.online or not h.inv:
        raise RuntimeError("node %s is offline" % hid)
    did = spec["id"]
    task.set("PREFLIGHT", None)
    ensure_runtime(task, hid, spec["runtime"])
    existing = find_dep(hid, did)
    port = int(spec["port"])
    if not (1024 <= port <= 65535):
        raise RuntimeError("port must be 1024–65535")
    if port in used_ports(hid) and not (existing and existing["spec"].get("port") == port):
        raise RuntimeError("port %d is already in use on %s" % (port, hid))
    for d in (h.slow or {}).get("deps", []):
        if d["spec"]["id"] != did and d["spec"].get("port") == port:
            raise RuntimeError("port %d is reserved by deployment %s" % (port, d["spec"]["name"]))
    spec["model"]["path"] = resolve_model(task, hid, spec["model"])
    o = spec.setdefault("opts", {})
    for k in ("mmproj", "vision"):
        if o.get(k):
            o[k] = resolve_aux(task, hid, o[k], o.pop(k + "_host", None))
        o.pop(k + "_host", None)
    task.check()
    task.set("WRITE UNIT labctl-%s.service" % did, None)
    script, spec2 = unit_files(hid, spec)
    task.say("$ " + spec2["cmd"])
    script += "systemctl --user reset-failed labctl-%s.service 2>/dev/null || true\n" % did
    script += "systemctl --user %s labctl-%s.service 2>&1 || true\n" % ("enable" if spec.get("autostart") else "disable", did)
    if start:
        script += "systemctl --user restart labctl-%s.service\n" % did
    rc, out, err = run(hid, script, timeout=60)
    if rc != 0:
        raise RuntimeError("unit install failed: %s" % (err or out)[-300:])
    if start:
        task.meta["dep"] = did
        if wait_online(task, hid, did) and spec["runtime"] == "jev" and "--device cuda" in spec2.get("cmd", ""):
            # the first request on a node compiles the GPU kernels (tens of seconds); spend that here, not on a caller
            task.set("WARM UP — compiling GPU kernels on first use", None)
            key = ((spec.get("opts") or {}).get("api_keys") or "").split(",")[0].strip() or "labctl"
            body = json.dumps({"model": "jev-latest", "state": "warm-up", "questions": {"q": {"type": "noul", "instructions": "Is this a warm-up?"}}})
            t0 = time.time()
            rc, out, _ = run(hid, "curl -s -m 240 -o /dev/null -w '%%{http_code}' -H %s -H 'Content-Type: application/json' -d %s http://127.0.0.1:%d/v1/systemone"
                             % (q("Authorization: Bearer " + key), q(body), port), timeout=260)
            task.say("warm-up request: HTTP %s in %.1f s" % (out.strip() or "no answer", time.time() - t0))


def dep_action(hid, did, action):
    if not ID_RE.match(did):
        raise RuntimeError("bad id")
    u = "labctl-%s.service" % did
    if action in ("start", "stop", "restart"):
        s = "systemctl --user reset-failed %s 2>/dev/null; systemctl --user %s %s 2>&1" % (u, action, u)
    elif action in ("enable", "disable"):
        s = "systemctl --user %s %s 2>&1" % (action, u)
    elif action == "remove":
        s = ("systemctl --user stop %s 2>&1; systemctl --user disable %s 2>/dev/null; "
             "rm -f ~/.config/systemd/user/%s ~/.labctl/deployments/%s.json ~/.labctl/deployments/%s.sh ~/.labctl/logs/%s.log; "
             "systemctl --user daemon-reload; systemctl --user reset-failed %s 2>/dev/null; true" % (u, u, u, did, did, did, u))
    else:
        raise RuntimeError("bad action")
    rc, out, err = run(hid, s, timeout=90)
    if rc != 0:
        raise RuntimeError((out + err).strip()[-300:] or "exit %d" % rc)
    return out


def do_migrate(task, src, did, dst, overrides):
    d = find_dep(src, did)
    if not d:
        raise RuntimeError("deployment %s not found on %s" % (did, src))
    spec = copy.deepcopy(d["spec"])
    spec.pop("cmd", None)
    was_running = d["state"] in ("online", "loading")
    cat = merged_models()
    key = spec["model"].get("key")
    if not key:
        for m in cat:
            if src in m["loc"] and m["loc"][src]["path"] == spec["model"]["path"]:
                key = m["key"]
                break
    spec["model"]["key"] = key
    o = spec.setdefault("opts", {})
    for k in ("mmproj", "vision"):
        if o.get(k):
            o[k + "_host"] = src
    spec.update(overrides or {})
    spec["id"] = did
    stop_first = bool((overrides or {}).get("stop_first"))
    spec.pop("stop_first", None)
    if stop_first and was_running:
        task.set("STOP on %s" % src.upper(), None)
        dep_action(src, did, "stop")
    try:
        do_deploy(task, dst, spec, start=was_running or bool((overrides or {}).get("start")))
    except Exception:
        task.say("target failed — rolling back on %s, source engine on %s left untouched" % (dst.upper(), src.upper()))
        try:
            dep_action(dst, did, "remove")
            if stop_first and was_running:
                dep_action(src, did, "start")
                task.say("source engine restarted on %s" % src.upper())
        except Exception as e:
            task.say("rollback: %s" % e)
        raise
    task.set("DECOMMISSION on %s" % src.upper(), None)
    dep_action(src, did, "remove")


# ════════════════════════════ network tests ════════════════════════════
NETTEST = {}                       # "src>dst" -> result
NETLOCK = threading.Lock()
NETTEST_PATH = os.path.join(STATE_DIR, "nettest.json")
try:
    NETTEST.update(json.load(open(NETTEST_PATH)))
except Exception:
    pass

SINK_PY = r"""
import socket, time
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("0.0.0.0", %(port)d)); s.listen(1); s.settimeout(12)
print("READY", flush=True)
c, a = s.accept(); c.settimeout(10); n = 0; t0 = None
while True:
    b = c.recv(1 << 20)
    if not b: break
    if t0 is None: t0 = time.time()
    n += len(b)
print("RESULT", n, time.time() - t0 if t0 else 0, flush=True)
"""
SEND_PY = r"""
import socket, struct, time
s = socket.create_connection(("%(addr)s", %(port)d), timeout=5); b = bytes(1 << 18); t0 = time.time(); n = 0
while time.time() - t0 < %(secs)f: n += s.send(b)
try:
    ti = s.getsockopt(socket.IPPROTO_TCP, socket.TCP_INFO, 232)
    print("TCP", struct.unpack_from("I", ti, 100)[0], struct.unpack_from("I", ti, 68)[0], struct.unpack_from("I", ti, 20)[0], flush=True)
except Exception as e:
    print("TCP 0 0 0", flush=True)
s.close()
"""


def link_speed(hid):
    """Negotiated speed (Mb/s) of the node's default wired interface, or 0."""
    net = ((HOSTS[hid].inv or {}).get("net") or {}).get("ifaces") or []
    for i in net:
        if i.get("default") and i.get("kind") == "ethernet":
            return i.get("speed") or 0
    for i in net:
        if i.get("kind") == "ethernet" and i.get("state") == "up" and i.get("speed"):
            return i["speed"]
    return 0


def net_test(task, src, dst, secs=3.0):
    """Measured TCP throughput src → dst (memory to memory, no disk)."""
    port = int(CFG.get("nettest_port", 7719))
    addr = live_addr(dst)
    if not addr:
        raise RuntimeError("%s has no addr in lab.json" % dst)
    task.set("%s → %s" % (HOSTS_LABEL(src), HOSTS_LABEL(dst)))
    box = {}

    def sink():
        box["sink"] = run(dst, "python3 - <<'PY'\n" + SINK_PY % {"port": port} + "\nPY", timeout=secs + 25)
    th = threading.Thread(target=sink, daemon=True)
    th.start()
    time.sleep(1.3)
    rc, out, err = run(src, "python3 - <<'PY'\n" + SEND_PY % {"addr": addr, "port": port, "secs": secs} + "\nPY", timeout=secs + 15)
    th.join(secs + 26)
    srs = box.get("sink", (1, "", "sink did not finish"))
    m = re.search(r"RESULT (\d+) ([\d.]+)", srs[1])
    if rc != 0 or not m or float(m.group(2)) <= 0:
        why = (err.strip().splitlines() or srs[2].strip().splitlines() or ["no data received"])[-1][:200]
        res = {"ok": False, "err": why, "ts": time.time()}
        task.say("%s → %s  FAILED: %s" % (src, dst, why))
    else:
        nbytes, dt = int(m.group(1)), float(m.group(2))
        t = re.search(r"TCP (\d+) (\d+) (\d+)", out)
        cap = min([x for x in (link_speed(src), link_speed(dst)) if x] or [0])
        res = {"ok": True, "mbps": round(nbytes * 8 / dt / 1e6, 1), "bytes": nbytes, "secs": round(dt, 2),
               "retrans": int(t.group(1)) if t else None, "rtt_us": int(t.group(2)) if t else None,
               "mss": int(t.group(3)) if t else None, "cap": cap, "ts": time.time()}
        task.say("%s → %s  %.0f Mb/s  (%s in %.1fs, %s retransmits%s)" % (
            src, dst, res["mbps"], fmt_bytes(nbytes), dt, res["retrans"], ", link limit %d Mb/s" % cap if cap else ""))
    NETTEST["%s>%s" % (src, dst)] = res
    try:
        json.dump(NETTEST, open(NETTEST_PATH, "w"))
    except Exception:
        pass
    HUB.publish("net", {"tests": NETTEST})
    return res


def HOSTS_LABEL(hid):
    try:
        return host_cfg(hid).get("callsign") or hid
    except KeyError:
        return hid


def net_test_many(task, pairs, secs):
    if not NETLOCK.acquire(blocking=False):
        raise RuntimeError("another link test is running")
    try:
        for n, (a, b) in enumerate(pairs):
            task.check()
            task.set(progress=n / len(pairs))
            if not (HOSTS[a].online and HOSTS[b].online):
                task.say("%s → %s  skipped (node offline)" % (a, b))
                continue
            net_test(task, a, b, secs)
        task.set("LINK TEST COMPLETE", progress=1)
    finally:
        NETLOCK.release()


# ════════════════════════════ drive tests ════════════════════════════
DISKTEST = {}                      # "host:dev" -> result
DISKTEST_PATH = os.path.join(STATE_DIR, "disktest.json")
DISKLOCKS = collections.defaultdict(threading.Lock)
try:
    DISKTEST.update(json.load(open(DISKTEST_PATH)))
except Exception:
    pass

BENCH_PY = r"""
import mmap, os, random, sys, time
dev, secs = sys.argv[1], float(sys.argv[2])
fd = os.open(dev, os.O_RDONLY | os.O_DIRECT)
size = os.lseek(fd, 0, 2)
blk = 1 << 20; buf = mmap.mmap(-1, blk); off = (int(size * 0.05) // blk) * blk; n = 0; t0 = time.perf_counter()
while time.perf_counter() - t0 < secs:
    got = os.preadv(fd, [buf], off)
    if got <= 0: off = 0; continue
    n += got; off += got
print("SEQ", n, time.perf_counter() - t0, flush=True)
buf = mmap.mmap(-1, 4096); lat = []; t0 = time.perf_counter()
while time.perf_counter() - t0 < 2:
    off = random.randrange(size // 4096) * 4096; t = time.perf_counter(); os.preadv(fd, [buf], off); lat.append(time.perf_counter() - t)
el = time.perf_counter() - t0; lat.sort()
print("RAND", len(lat) / el, 1e6 * sum(lat) / len(lat), 1e6 * lat[int(len(lat) * .99)], flush=True)
"""


def drive_info(hid, dev):
    for d in ((HOSTS[hid].inv or {}).get("storage") or {}).get("drives", []):
        if d["name"] == dev:
            return d
    return None


def disk_test(task, hid, dev, secs=3):
    """Read-only benchmark of one drive: sequential 1 MiB reads, then random 4 KiB reads at queue depth 1.
    Both bypass the page cache (O_DIRECT) and never write."""
    d = drive_info(hid, dev)
    if not d or not re.match(r"^[a-z0-9]+$", dev):
        raise RuntimeError("unknown drive %s on %s" % (dev, hid))
    task.set("%s /dev/%s — sequential, then random 4K" % (HOSTS_LABEL(hid), dev))
    rc, out, err = run(hid, "sudo -n python3 - /dev/%s %d <<'PY'\n%s\nPY" % (dev, secs, BENCH_PY), timeout=secs + 60)
    res = {"ts": time.time(), "ok": False}
    m = re.search(r"SEQ (\d+) ([\d.]+)", out)
    if not m or float(m.group(2)) <= 0:
        res["err"] = ((err.strip().splitlines() or out.strip().splitlines() or ["no output"])[-1])[-200:]
        task.say("%s /dev/%s  FAILED: %s" % (hid, dev, res["err"]))
    else:
        res.update(ok=True, seq=round(int(m.group(1)) / float(m.group(2)) / 1e6, 1))
        m = re.search(r"RAND ([\d.]+) ([\d.]+) ([\d.]+)", out)
        if m:
            res.update(iops=round(float(m.group(1))), lat_us=round(float(m.group(2))), p99_us=round(float(m.group(3))))
        task.say("%s /dev/%s  %s  sequential %.0f MB/s%s" % (hid, dev, d.get("model", ""), res["seq"],
                 "  ·  random 4K %d IOPS, %.2f ms avg" % (res["iops"], res["lat_us"] / 1000.0) if m else ""))
    DISKTEST["%s:%s" % (hid, dev)] = res
    try:
        json.dump(DISKTEST, open(DISKTEST_PATH, "w"))
    except Exception:
        pass
    HUB.publish("disktest", {"tests": DISKTEST})
    return res


def disk_test_host(task, hid, devs):
    if not (HOSTS[hid].inv or {}).get("sudo"):
        raise RuntimeError("%s has no passwordless sudo — raw devices cannot be read" % hid)
    if not DISKLOCKS[hid].acquire(blocking=False):
        raise RuntimeError("a drive test is already running on %s" % hid)
    try:
        for n, dev in enumerate(devs):
            task.check()
            task.set(progress=n / len(devs))
            disk_test(task, hid, dev)
        task.set("DRIVE TEST COMPLETE", progress=1)
    finally:
        DISKLOCKS[hid].release()


# ════════════════════════════ load balancer ════════════════════════════
def gw_backends():
    """Every engine the lab is serving, in the shape the balancer wants."""
    out = []
    for hid, h in list(HOSTS.items()):
        try:
            c = host_cfg(hid)
        except KeyError:
            continue
        on = h.online and time.time() - h.last < 12
        local = not c.get("ssh")
        pub = live_addr(hid)
        addr = "127.0.0.1" if local else pub
        if not addr:
            continue
        slow = h.slow or {}
        for d in slow.get("deps", []):
            sp = d["spec"]
            if not sp.get("port"):
                continue
            bind = str(sp.get("bind") or "0.0.0.0")
            opts = sp.get("opts") or {}
            out.append({"id": "%s:%d" % (hid, sp["port"]), "host": hid, "addr": addr, "addr_public": pub or addr, "port": int(sp["port"]),
                        "rt": sp.get("runtime"), "name": sp.get("name"), "dep": sp.get("id"),
                        "models": [m for m in (d.get("served") or []) if m] or [sp.get("name")],
                        "state": "node offline" if not on else ("up" if d.get("state") == "online" else d.get("state") or "down"),
                        "slots": max(int(opts.get("parallel") or 1), 1), "managed": True,
                        "loopback": bind.startswith("127.") or bind in ("localhost", "::1"), "local": local,
                        "api_key": opts.get("api_key") or (opts.get("api_keys") or "").split(",")[0].strip()})
        sv = slow.get("serving", [])
        pids = {s.get("pid") for s in sv}
        for s in sv:
            if s.get("ppid") in pids or s.get("rt") == "strata-engine" or not s.get("port"):
                continue
            bind = str(s.get("bind") or "0.0.0.0")
            out.append({"id": "%s:%d" % (hid, s["port"]), "host": hid, "addr": addr, "addr_public": pub or addr, "port": int(s["port"]),
                        "rt": s.get("rt"), "name": s.get("alias") or s.get("unit") or s.get("rt"), "dep": None,
                        "models": [m for m in (s.get("served") or []) if m],
                        "state": "node offline" if not on else ("up" if s.get("health") == "up" else "loading" if s.get("health") == "loading" else "down"),
                        "slots": 1, "managed": False, "loopback": bind.startswith("127.") or bind in ("localhost", "::1"),
                        "local": local, "api_key": ""})
    return out


GW = gateway.Gateway(gw_backends, lambda ev, data: HUB.publish(ev, data), log_event)


def gw_configure():
    lan = next((live_addr(h["id"]) for h in CFG["hosts"] if not h.get("ssh") and live_addr(h["id"])), None)
    GW.configure(CFG.get("gateway") or {}, lan)


def save_cfg():
    tmp = CFG_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(CFG, f, indent=2)
    os.replace(tmp, CFG_PATH)


# ════════════════════════════ alerts ════════════════════════════
def compute_alerts():
    a = {}

    def add(aid, level, host, msg):
        a[aid] = {"id": aid, "level": level, "host": host, "msg": msg}
    for hid, h in list(HOSTS.items()):
        s = h.snapshot()
        if not s["online"]:
            add(hid + ":offline", "crit", hid, "NODE OFFLINE")
            continue
        inv, fast, slow = s["inv"] or {}, s["fast"] or {}, s["slow"] or {}
        for d in slow.get("disks", []):
            if d.get("remote"):
                continue
            pct = 100 * (1 - d["free"] / max(d["total"], 1))
            if pct >= 95 and d["free"] < 25 * 2 ** 30:
                add("%s:disk:%s" % (hid, d["mnt"]), "crit", hid, "VOLUME %s %.0f%% FULL — %s free" % (d["mnt"], pct, fmt_bytes(d["free"])))
            elif pct >= 93:
                add("%s:disk:%s" % (hid, d["mnt"]), "warn", hid, "VOLUME %s %.0f%% full — %s free" % (d["mnt"], pct, fmt_bytes(d["free"])))
        for g in fast.get("gpus", []):
            if (g.get("temp") or 0) >= 85:
                add("%s:gputemp:%d" % (hid, g["i"]), "crit", hid, "GPU%d THERMAL %d°C" % (g["i"], g["temp"]))
        if (fast.get("temp") or 0) >= 98:
            add(hid + ":cputemp", "warn", hid, "CPU THERMAL %d°C" % fast["temp"])
        m = fast.get("mem")
        if m and m["avail"] / max(m["total"], 1) < 0.05:
            add(hid + ":mem", "crit", hid, "MEMORY PRESSURE — %s available" % fmt_bytes(m["avail"]))
        nets = (slow.get("nets") or {})
        for i in (inv.get("net") or {}).get("ifaces", []):
            if i.get("kind") != "ethernet" or i.get("state") != "up":
                continue
            sp, cap, far = i.get("speed") or 0, max(i.get("supported") or [0]), max(i.get("partner") or [0])
            if 0 < sp < 1000:
                why = " — NIC supports %s, far end offers only %s (switch port or cable)" % (fmt_speed(cap), fmt_speed(far)) if cap and far and far < cap else ""
                add("%s:link:%s" % (hid, i["name"]), "warn", hid, "LINK %s DEGRADED — negotiated %d Mb/s%s" % (i["name"], sp, why))
            if i.get("duplex") == "half":
                add("%s:duplex:%s" % (hid, i["name"]), "warn", hid, "LINK %s HALF DUPLEX" % i["name"])
        for d in (inv.get("storage") or {}).get("drives", []):
            sm, did = d.get("smart") or {}, "%s:drive:%s" % (hid, d["name"])
            label = "DRIVE %s (%s)" % (d["name"], (d.get("model") or d.get("kind") or "")[:28])
            if sm.get("passed") is False or (sm.get("crit") or 0) > 0:
                add(did, "crit", hid, "%s SMART FAILING" % label)
                continue
            bad = [("%d pending sectors" % sm["pending"]) if sm.get("pending") else "", ("%d uncorrectable sectors" % sm["uncorrect"]) if sm.get("uncorrect") else "",
                   ("%d reallocated sectors" % sm["realloc"]) if sm.get("realloc") else "", ("%d media errors" % sm["media_err"]) if sm.get("media_err") else "",
                   ("%d%% of rated life used" % sm["wear"]) if (sm.get("wear") or 0) >= 90 else "",
                   ("spare blocks %d%%" % sm["spare"]) if sm.get("spare") is not None and sm.get("spare_thr") is not None and sm["spare"] <= sm["spare_thr"] else ""]
            bad = [b for b in bad if b]
            if bad:
                add(did, "warn", hid, "%s — %s" % (label, ", ".join(bad)))
            live = (slow.get("io") or {}).get(d["name"], {}).get("temp") or sm.get("temp") or 0
            if live >= (55 if d.get("rota") else 75):
                add(did + ":temp", "warn", hid, "%s THERMAL %d°C" % (label, live))
        for m in (inv.get("storage") or {}).get("md", []):
            if m.get("have", 0) < m.get("want", 0) or "_" in m.get("map", ""):
                add("%s:md:%s" % (hid, m["name"]), "crit", hid, "ARRAY %s DEGRADED [%s]" % (m["name"], m.get("map")))
        psi = slow.get("psi") or {}
        if psi.get("full60", 0) >= 30:
            add(hid + ":iopsi", "warn", hid, "I/O STALL — tasks blocked on disk %d%% of the last minute" % psi["full60"])
        for peer, r in (slow.get("rtt") or {}).items():
            if r.get("loss", 0) >= 25 and (peer == "_gw" or (peer in HOSTS and HOSTS[peer].online)):
                add("%s:loss:%s" % (hid, peer), "warn", hid, "PACKET LOSS %d%% → %s" % (r["loss"], "gateway" if peer == "_gw" else HOSTS_LABEL(peer)))
        for c in slow.get("docker", []):
            st = (c.get("status") or "").lower()
            if c.get("state") == "restarting" or "restarting" in st:
                add("%s:ctr:%s" % (hid, c["name"]), "warn", hid, "CONTAINER %s CRASH-LOOPING" % c["name"])
            elif "unhealthy" in st:
                add("%s:ctr:%s" % (hid, c["name"]), "warn", hid, "CONTAINER %s UNHEALTHY" % c["name"])
        for d in slow.get("deps", []):
            if d["state"] == "failed":
                add("%s:dep:%s" % (hid, d["spec"]["id"]), "crit", hid, "ENGINE %s FAILED (%s)" % (d["spec"]["name"], d.get("result")))
    if GW.cfg.get("enabled", True) and GW.listen_err:
        add("gw:listen", "crit", None, "BALANCER cannot listen on %s" % GW.listen_err)
    return a


def fmt_speed(mb):
    return ("%gG" % (mb / 1000.0)) if mb >= 1000 else "%dM" % mb


def alert_loop():
    global ALERTS
    time.sleep(6)
    first = True                 # standing conditions are not news on start-up
    while True:
        try:
            new = compute_alerts()
            old = ALERTS
            for k, v in new.items():
                if k not in old and not first:
                    log_event(v["level"], v["host"], v["msg"])
            first = False
            for k, v in old.items():
                if k not in new:
                    log_event("ok", v["host"], "CLEARED — " + v["msg"])
            if set(new) != set(old) or any(new[k]["msg"] != old[k]["msg"] for k in new if k in old):
                ALERTS = new
                HUB.publish("alerts", list(new.values()))
            ALERTS = new
        except Exception as e:
            sys.stderr.write("alert loop: %r\n" % e)
        time.sleep(4)


# ════════════════════════════ HTTP ════════════════════════════
def full_state():
    with LOCK:
        hosts = {hid: h.snapshot() for hid, h in HOSTS.items()}
        tasks = [t.to_json() for t in TASKS.values()]
        events = list(EVENTS)[-150:]
    pub = {k: CFG.get(k) for k in ("name", "ds4_repo", "ds4_branch")}
    pub["hosts"] = [{k: h.get(k) for k in ("id", "callsign", "label", "role", "ssh")} |
                    {"addr": live_addr(h["id"]), "addr_cfg": h.get("addr"), "route": (ADDRS.get(h["id"]) or {}).get("route"),
                     "model_dir": host_cfg(h["id"]).get("model_dir"), "local": not h.get("ssh")} for h in CFG["hosts"]]
    return {"now": time.time(), "cfg": pub, "hosts": hosts, "models": merged_models(), "tasks": tasks,
            "events": events, "alerts": list(ALERTS.values()), "schemas": SCHEMAS, "controller": socket.gethostname(),
            "gw": GW.snapshot(), "nettests": NETTEST, "disktests": DISKTEST}


class ApiError(Exception):
    def __init__(self, msg, code=400):
        super().__init__(msg)
        self.code = code


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "labctl"

    def log_message(self, *a):
        pass

    # ── helpers ──
    def send_json(self, obj, code=200):
        body = json.dumps(obj, separators=(",", ":")).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def guard(self, mutating):
        host = (self.headers.get("Host") or "").split(":")[0].strip("[]")
        allowed = {"localhost", "127.0.0.1", "::1", socket.gethostname()} | set(CFG.get("allowed_hosts", []))
        bind = CFG.get("bind", "127.0.0.1")
        if bind not in ("127.0.0.1", "localhost", "::1"):
            allowed |= {bind} | {h.get("addr") for h in CFG["hosts"]} | {live_addr(h["id"]) for h in CFG["hosts"]}
        if host not in allowed:
            raise ApiError("host not allowed", 403)
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlparse(origin).netloc != self.headers.get("Host"):
            raise ApiError("cross-origin request refused", 403)
        tok = CFG.get("token") or ""
        if tok:
            got = self.headers.get("X-Labctl-Token") or urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("token", [""])[0]
            if not hmac.compare_digest(got, tok):
                raise ApiError("token required", 401)
        if mutating and self.headers.get("X-Labctl") != "1":
            raise ApiError("missing X-Labctl header", 403)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 4 << 20:
            raise ApiError("body too large", 413)
        return json.loads(self.rfile.read(n) or b"{}")

    def host_arg(self, hid):
        if hid not in HOSTS:
            raise ApiError("unknown host %r" % hid, 404)
        return hid

    def stream_headers(self, ctype="text/event-stream"):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    # ── GET ──
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        qs = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        try:
            if u.path.startswith("/api/"):
                self.guard(False)
                return self.api_get(u.path, qs)
            return self.static(u.path)
        except ApiError as e:
            self.send_json({"error": str(e)}, e.code)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            try:
                self.send_json({"error": repr(e)}, 500)
            except Exception:
                pass

    def static(self, path):
        if path in ("/", ""):
            path = "/index.html"
        fp = os.path.normpath(os.path.join(WEB, path.lstrip("/")))
        if not fp.startswith(WEB + os.sep) or not os.path.isfile(fp):
            self.send_json({"error": "not found"}, 404)
            return
        data = open(fp, "rb").read()
        self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(fp)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=86400" if "/fonts/" in fp else "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def api_get(self, path, qs):
        if path == "/api/state":
            return self.send_json(full_state())
        if path == "/api/stream":
            return self.sse_stream()
        if path == "/api/config":
            return self.send_json({"config": CFG, "path": CFG_PATH})
        if path == "/api/task":
            t = TASKS.get(qs.get("id", ""))
            if not t:
                raise ApiError("no such task", 404)
            return self.send_json(t.to_json(with_log=True))
        if path == "/api/logs":
            hid = self.host_arg(qs.get("host"))
            did = qs.get("id", "")
            if not ID_RE.match(did):
                raise ApiError("bad id")
            if qs.get("follow") == "0":
                return self.tail_once(hid, "tail -n %d ~/.labctl/logs/%s.log 2>&1" % (self.tail_n(qs), did))
            return self.pipe_stream(hid, "tail -n %d -F ~/.labctl/logs/%s.log 2>&1" % (int(qs.get("n", 200)), did))
        if path == "/api/unitlog":
            hid = self.host_arg(qs.get("host"))
            unit = qs.get("unit", "")
            if not re.match(r"^[\w@.:-]+$", unit):
                raise ApiError("bad unit")
            flag = "--user" if qs.get("scope") == "user" else ""
            if qs.get("follow") == "0":
                return self.tail_once(hid, "journalctl %s -u %s -n %d --no-pager -o short-iso 2>&1" % (flag, q(unit), self.tail_n(qs)))
            return self.pipe_stream(hid, "journalctl %s -u %s -n 200 -f --no-pager -o cat 2>&1" % (flag, q(unit)))
        if path == "/api/dockerlog":
            hid = self.host_arg(qs.get("host"))
            name = qs.get("name", "")
            if not re.match(r"^[\w.-]+$", name):
                raise ApiError("bad name")
            if qs.get("follow") == "0":
                return self.tail_once(hid, "docker logs --tail %d %s 2>&1" % (self.tail_n(qs), q(name)))
            return self.pipe_stream(hid, "docker logs --tail 200 -f %s 2>&1" % q(name))
        raise ApiError("not found", 404)

    @staticmethod
    def tail_n(qs):
        try:
            return min(max(int(qs.get("n", 200)), 1), 2000)
        except ValueError:
            raise ApiError("n must be a number")

    def tail_once(self, hid, cmd):
        """One-shot log tail as JSON — for callers that cannot hold a stream open (the MCP server)."""
        rc, out, err = run(hid, cmd, timeout=30)
        return self.send_json({"rc": rc, "lines": [l[-2000:] for l in (out or err).splitlines()]})

    def sse_stream(self):
        self.stream_headers()
        qu = HUB.subscribe()
        try:
            self.wfile.write(b"retry: 2000\n\n")
            self.wfile.flush()
            while True:
                try:
                    msg = qu.get(timeout=15)
                    chunks = [msg]
                    while len(chunks) < 64:
                        try:
                            chunks.append(qu.get_nowait())
                        except queue.Empty:
                            break
                    self.wfile.write(b"".join(chunks))
                except queue.Empty:
                    self.wfile.write(b": hb\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            HUB.unsubscribe(qu)

    def pipe_stream(self, hid, cmd, sse=True, stdin_b64=None):
        """Stream a remote command's stdout to the client."""
        self.stream_headers("text/event-stream" if sse else "text/plain; charset=utf-8")
        p = popen_cmd(hid, cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        fd = p.stdout.fileno()
        buf = b""
        last = time.time()
        try:
            while True:
                r, _, _ = select.select([fd], [], [], 1.0)
                if r:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    if sse:
                        buf += chunk
                        *lines, buf = buf.split(b"\n")
                        if lines:
                            self.wfile.write(b"".join(b"data: " + json.dumps(l.decode("utf-8", "replace")[-2000:]).encode() + b"\n\n" for l in lines))
                    else:
                        self.wfile.write(chunk)
                    self.wfile.flush()
                    last = time.time()
                elif p.poll() is not None:
                    break
                elif time.time() - last > 10:
                    self.wfile.write(b": hb\n\n" if sse else b"")
                    self.wfile.flush()
                    last = time.time()
            if sse:
                self.wfile.write(b"event: end\ndata: {}\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            try:
                p.kill()
            except Exception:
                pass

    # ── POST ──
    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        REQ.via = re.sub(r"[^\w.-]", "", self.headers.get("X-Labctl-Client") or "")[:12] or None
        try:
            self.guard(True)
            b = self.body()
            res = self.api_post(u.path, b)
            if res is not None:
                self.send_json(res)
        except ApiError as e:
            self.send_json({"error": str(e)}, e.code)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            try:
                self.send_json({"error": str(e) or repr(e)}, 500)
            except Exception:
                pass

    do_PUT = do_POST

    def api_post(self, path, b):
        if path == "/api/deploy":
            hid = self.host_arg(b.get("host"))
            spec = self.clean_spec(hid, b)
            title = "DEPLOY %s → %s" % (spec["name"], hid.upper())
            log_event("info", hid, "%s [%s :%s]" % (title, spec["runtime"], spec["port"]))
            t = spawn_task("deploy", title, hid, lambda t: do_deploy(t, hid, spec, start=b.get("start", True)),
                           {"dep": spec["id"], "runtime": spec["runtime"]})
            return {"task": t.id, "id": spec["id"]}
        if path == "/api/preview":
            hid = self.host_arg(b.get("host"))
            spec = self.clean_spec(hid, dict(b, id=b.get("id") or "preview-0000"))
            notes = []
            inv = HOSTS[hid].inv or {}
            rt = (inv.get("runtimes") or {}).get(spec["runtime"]) or {}
            if spec["runtime"] == "ds4" and not rt.get("fork"):
                notes.append({"level": "info", "msg": "ds4 fork %s@%s will be cloned and built on this node first"
                              % (CFG.get("ds4_repo", "").split("github.com/")[-1], CFG.get("ds4_branch", "main"))})
            elif spec["runtime"] == "jev" and not rt.get("installed"):
                donor = next((o for o, oh in HOSTS.items() if o != hid and oh.online and jev_info(o).get("installed")), None)
                notes.append({"level": "info" if donor else "crit", "msg": ("Jev will be copied from %s (about 1.8 GB) and its Python environment built on this node first — "
                              "that downloads PyTorch, several GB" % HOSTS_LABEL(donor)) if donor else "Jev is not installed here and no online node has it to copy from"})
            elif not rt.get("installed"):
                notes.append({"level": "crit", "msg": "%s runtime is not installed on this node" % SCHEMAS[spec["runtime"]]["label"]})
            cat = {m["key"]: m for m in merged_models()}
            m = cat.get(spec["model"].get("key") or "")
            if m:
                if hid in m["loc"]:
                    spec["model"]["path"] = m["loc"][hid]["path"]
                elif m["kind"] == "strata":
                    notes.append({"level": "crit", "msg": "Strata profile is bound to %s and cannot be relocated" % ", ".join(m["loc"])})
                    spec["model"]["path"] = next(iter(m["loc"].values()))["path"]
                elif m["kind"] == "jev":             # checkpoints travel with (or into) the node's Jev checkout
                    jd = rt.get("dir") or jev_managed_dir(hid).replace("~", inv.get("home", "~"), 1)
                    spec["model"]["path"] = jd + "/checkpoints/" + m["name"]
                    if rt.get("installed"):
                        notes.append({"level": "info", "size": m["size"], "msg": "checkpoint will be copied to this node (%s)" % fmt_bytes(m["size"])})
                else:
                    src = next((h for h in m["loc"] if HOSTS[h].online), None)
                    mdir = (host_cfg(hid).get("model_dir") or "~/labctl/models").replace("~", inv.get("home", "~"), 1)
                    spec["model"]["path"] = mdir + "/" + os.path.basename(next(iter(m["loc"].values()))["path"])
                    notes.append({"level": "info" if src else "crit", "src": src, "size": m["size"],
                                  "msg": ("weights will be transferred %s → %s (%s)" % (src.upper(), hid.upper(), fmt_bytes(m["size"])))
                                  if src else "no online node holds these weights"})
            port = spec["port"]
            ex = find_dep(hid, b.get("id") or "")
            if port in used_ports(hid) and not (ex and ex["spec"].get("port") == port):
                notes.append({"level": "crit", "msg": "port %d is already in use on this node" % port})
            try:
                cmd, env, cwd = build_launch(hid, spec)
                cmdline = " ".join(q(c) for c in cmd)
            except Exception as e:
                cmdline, env = "", {}
                notes.append({"level": "crit", "msg": "cannot build launch command: %s" % e})
            return {"cmd": cmdline, "env": env, "notes": notes}
        if path == "/api/deployment":
            hid = self.host_arg(b.get("host"))
            did, action = b.get("id", ""), b.get("action", "")
            d = find_dep(hid, did)
            name = d["spec"]["name"] if d else did
            if action == "update":
                if not d:
                    raise ApiError("no such deployment", 404)
                spec = self.clean_spec(hid, dict(b.get("spec") or {}, id=did), existing=d)
                restart = b.get("apply", d["state"] in ("online", "loading"))
                t = spawn_task("deploy", "RECONFIGURE %s @ %s" % (spec["name"], hid.upper()), hid,
                               lambda t: do_deploy(t, hid, spec, start=restart), {"dep": did})
                log_event("info", hid, "RECONFIGURE %s" % spec["name"])
                return {"task": t.id}
            out = dep_action(hid, did, action)
            log_event("warn" if action in ("stop", "remove") else "info", hid, "%s %s" % (action.upper(), name))
            return {"ok": True, "out": out}
        if path == "/api/migrate":
            src, dst = self.host_arg(b.get("from")), self.host_arg(b.get("to"))
            did = b.get("id", "")
            d = find_dep(src, did)
            if not d:
                raise ApiError("no such deployment", 404)
            if src == dst:
                raise ApiError("source and target are the same node")
            ov = {k: b[k] for k in ("port", "bind", "gpus", "opts", "extra", "autostart", "restart", "stop_first", "start", "env") if k in b}
            title = "MIGRATE %s  %s → %s" % (d["spec"]["name"], src.upper(), dst.upper())
            log_event("info", dst, title)
            t = spawn_task("migrate", title, dst, lambda t: do_migrate(t, src, did, dst, ov), {"dep": did, "from": src})
            return {"task": t.id}
        if path == "/api/task/cancel":
            t = TASKS.get(b.get("id", ""))
            if not t:
                raise ApiError("no such task", 404)
            t.cancel.set()
            for p in t.procs:
                try:
                    p.kill()
                except Exception:
                    pass
            return {"ok": True}
        if path == "/api/task/clear":
            with LOCK:
                for k in [k for k, t in TASKS.items() if t.status != "running"]:
                    TASKS.pop(k)
            HUB.publish("tasks", [t.to_json() for t in TASKS.values()])
            return {"ok": True}
        if path == "/api/runtime":
            hid = self.host_arg(b.get("host"))
            rt, action = b.get("runtime"), b.get("action")
            if rt == "ds4" and action == "install":
                t = spawn_task("runtime", "INSTALL ds4 (%s) @ %s" % (CFG.get("ds4_repo", "").split("github.com/")[-1], hid.upper()),
                               hid, lambda t: install_ds4(t, hid), {"runtime": "ds4"})
                return {"task": t.id}
            if rt == "jev" and action == "install":
                t = spawn_task("runtime", "INSTALL Jev @ %s" % hid.upper(), hid, lambda t: install_jev(t, hid), {"runtime": "jev"})
                return {"task": t.id}
            if rt == "llamacpp" and action == "install":
                t = spawn_task("runtime", "BUILD llama.cpp @ %s" % hid.upper(), hid, lambda t: install_llamacpp(t, hid), {"runtime": "llamacpp"})
                return {"task": t.id}
            raise ApiError("unsupported runtime action")
        if path == "/api/serving":
            hid = self.host_arg(b.get("host"))
            action = b.get("action")
            unit, scope, pid = b.get("unit"), b.get("scope"), int(b.get("pid") or 0)
            if unit:
                if not re.match(r"^[\w@.:-]+$", unit) or action not in ("stop", "start", "restart"):
                    raise ApiError("bad request")
                cmd = ("systemctl --user %s %s" if scope == "user" else "sudo -n systemctl %s %s") % (action, q(unit))
            elif pid > 1 and action == "stop":
                cmd = "kill %d" % pid
            else:
                raise ApiError("bad request")
            rc, out, err = run(hid, cmd + " 2>&1", timeout=60)
            log_event("warn", hid, "%s %s" % (action.upper(), unit or ("pid %d" % pid)))
            if rc != 0:
                raise ApiError((out + err).strip()[-300:] or "failed")
            return {"ok": True}
        if path == "/api/docker":
            hid = self.host_arg(b.get("host"))
            name, action = b.get("name", ""), b.get("action")
            if not re.match(r"^[\w.-]+$", name) or action not in ("start", "stop", "restart"):
                raise ApiError("bad request")
            rc, out, err = run(hid, "docker %s %s 2>&1" % (action, q(name)), timeout=90)
            log_event("warn", hid, "CONTAINER %s %s" % (action.upper(), name))
            if rc != 0:
                raise ApiError((out + err).strip()[-300:] or "failed")
            return {"ok": True}
        if path == "/api/gpu":
            hid = self.host_arg(b.get("host"))
            idx, pl = int(b.get("index", 0)), int(b.get("power_limit", 0))
            if not 50 <= pl <= 1000:
                raise ApiError("power limit out of range")
            rc, out, err = run(hid, "sudo -n nvidia-smi -i %d -pl %d 2>&1" % (idx, pl), timeout=30)
            if rc != 0:
                raise ApiError((out + err).strip()[-300:] or "failed")
            log_event("info", hid, "GPU%d POWER CAP → %d W" % (idx, pl))
            return {"ok": True, "out": out.strip()}
        if path == "/api/exec":
            hid = self.host_arg(b.get("host"))
            cmd = b.get("cmd", "")
            if not cmd.strip():
                raise ApiError("empty command")
            log_event("info", hid, "EXEC $ " + cmd[:120])
            rc, out, err = run(hid, cmd, timeout=min(int(b.get("timeout", 60)), 600))
            return {"rc": rc, "out": out[-200000:], "err": err[-20000:]}
        if path == "/api/chat":
            hid = self.host_arg(b.get("host"))
            port = int(b.get("port", 0))
            if not 1 <= port <= 65535:
                raise ApiError("bad port")
            payload = base64.b64encode(json.dumps(b.get("body") or {}).encode()).decode()
            hdr = ""
            if b.get("api_key"):
                hdr = "-H %s" % q("Authorization: Bearer " + b["api_key"])
            route = "systemone" if b.get("route") == "systemone" else "chat/completions"
            if route == "systemone" and not hdr:
                hdr = "-H 'Authorization: Bearer labctl'"       # Jev wants a bearer even when it accepts any key
            cmd = ("echo %s | base64 -d | curl -sN -m 600 -H 'Content-Type: application/json' %s -d @- http://127.0.0.1:%d/v1/%s"
                   % (payload, hdr, port, route))
            return self.pipe_cmd_stdin(hid, cmd)
        if path == "/api/power":
            hid = self.host_arg(b.get("host"))
            action = b.get("action")
            if action not in ("reboot", "poweroff") or b.get("confirm") != hid:
                raise ApiError("confirmation mismatch")
            log_event("crit", hid, "POWER %s ISSUED BY OPERATOR" % action.upper())
            rc, out, err = run(hid, "sudo -n systemctl %s 2>&1" % action, timeout=30)
            return {"ok": rc == 0, "out": (out + err).strip()}
        if path == "/api/wake":
            hid = self.host_arg(b.get("host"))
            mac = HOSTS[hid].mac
            if not mac:
                raise ApiError("no MAC address on record for %s" % hid)
            pkt = b"\xff" * 6 + bytes.fromhex(mac.replace(":", "")) * 16
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            for port in (9, 7):
                s.sendto(pkt, ("255.255.255.255", port))
            s.close()
            log_event("info", hid, "WAKE-ON-LAN → %s" % mac)
            return {"ok": True, "mac": mac}
        if path == "/api/disktest":
            targets = [self.host_arg(b["host"])] if b.get("host") else [h["id"] for h in CFG["hosts"] if HOSTS[h["id"]].online]
            started = []
            for hid in targets:
                names = [d["name"] for d in ((HOSTS[hid].inv or {}).get("storage") or {}).get("drives", []) if d.get("tran") != "usb"]
                devs = [b["dev"]] if b.get("dev") else names
                if not devs or any(d not in names for d in devs):
                    if b.get("dev"):
                        raise ApiError("unknown drive")
                    continue
                title = "DRIVE TEST %s %s" % (HOSTS_LABEL(hid), "/dev/" + devs[0] if len(devs) == 1 else "— %d drives" % len(devs))
                started.append(spawn_task("disk", title, hid, lambda task, hid=hid, devs=devs: disk_test_host(task, hid, devs)).id)
            if not started:
                raise ApiError("no drives to test")
            return {"tasks": started}
        if path == "/api/nettest":
            secs = min(max(float(b.get("secs", 3)), 1), 10)
            ids = [h["id"] for h in CFG["hosts"] if HOSTS[h["id"]].online]
            if b.get("src") and b.get("dst"):
                src, dst = self.host_arg(b["src"]), self.host_arg(b["dst"])
                if src == dst:
                    raise ApiError("source and target are the same node")
                pairs = [(src, dst)] + ([(dst, src)] if b.get("both") else [])
            else:
                pairs = [(a, c) for a in ids for c in ids if a != c]
            if not pairs:
                raise ApiError("need two online nodes")
            title = "LINK TEST %s" % (" ⇄ ".join(HOSTS_LABEL(x) for x in pairs[0]) if len(pairs) <= 2 else "— %d paths" % len(pairs))
            t = spawn_task("net", title, None, lambda task: net_test_many(task, pairs, secs))
            return {"task": t.id, "pairs": len(pairs)}
        if path == "/api/gateway":
            g = dict(CFG.get("gateway") or {})
            if "strategy" in b:
                if b["strategy"] not in gateway.STRATEGIES:
                    raise ApiError("unknown strategy")
                g["strategy"] = b["strategy"]
            if "bind" in b:
                if b["bind"] not in ("lan", "local"):
                    raise ApiError("bind must be lan or local")
                g["bind"] = b["bind"]
            if "enabled" in b:
                g["enabled"] = bool(b["enabled"])
            if "port" in b:
                if not 1024 <= int(b["port"]) <= 65535:
                    raise ApiError("bad port")
                g["port"] = int(b["port"])
            if "key" in b:
                g["key"] = str(b["key"] or "")
            if b.get("backend"):
                dis = set(g.get("disabled") or [])
                (dis.add if b.get("disabled") else dis.discard)(str(b["backend"]))
                g["disabled"] = sorted(dis)
                log_event("info", None, "BALANCER %s %s" % ("drained" if b.get("disabled") else "restored", b["backend"]))
            CFG["gateway"] = g
            save_cfg()
            gw_configure()
            if any(k in b for k in ("strategy", "bind", "enabled", "port", "key")):
                log_event("info", None, "BALANCER reconfigured — %s · %s · %s" % (
                    "ON" if g.get("enabled", True) else "OFF", g.get("bind", "lan").upper(), g.get("strategy", "least_busy")))
            snap = GW.snapshot()
            HUB.publish("gw", snap)
            return {"ok": True, "gw": snap}
        if path == "/api/gateway/test":
            import http.client
            g = CFG.get("gateway") or {}
            body = json.dumps({"model": str(b.get("model") or ""), "max_tokens": int(b.get("max_tokens", 48)), "stream": False,
                               "messages": [{"role": "user", "content": str(b.get("prompt") or "Reply with the single word: nominal")}]})
            jev = any(x.get("rt") == "jev" for x in gw_backends() if str(b.get("model") or "") in (x.get("models") or []))
            if jev:
                body = json.dumps({"model": str(b.get("model")), "state": str(b.get("prompt") or "I was charged twice this month. Get me a human."),
                                   "questions": {"is_human_escalation": {"type": "noul", "instructions": "Is the customer asking for a human?"}}})
            hd = {"Content-Type": "application/json"}
            if g.get("key"):
                hd["Authorization"] = "Bearer " + g["key"]
            t0 = time.time()
            c = http.client.HTTPConnection("127.0.0.1", int(g.get("port", 7710)), timeout=180)
            try:
                c.request("POST", "/v1/systemone" if jev else "/v1/chat/completions", body=body, headers=hd)
                r = c.getresponse()
                raw = r.read().decode("utf-8", "replace")
            except Exception as e:
                raise ApiError("balancer unreachable: %s" % e, 502)
            finally:
                c.close()
            try:
                j = json.loads(raw)
            except Exception:
                j = {}
            msg = ((j.get("choices") or [{}])[0].get("message") or {})
            return {"ok": r.status < 400, "status": r.status, "ms": round((time.time() - t0) * 1000), "node": r.getheader("X-Labctl-Node"),
                    "engine": r.getheader("X-Labctl-Engine"), "text": (json.dumps(j.get("answers")) if jev and j.get("answers") else msg.get("content") or msg.get("reasoning_content") or "")[:600],
                    "usage": j.get("usage"), "error": (j.get("error") or {}).get("message") if isinstance(j.get("error"), dict) else j.get("error")}
        if path == "/api/rescan":
            for hid in ([b["host"]] if b.get("host") in HOSTS else list(HOSTS)):
                HOSTS[hid].restart()
            return {"ok": True}
        if path == "/api/config":
            new = b.get("config")
            if not isinstance(new, dict) or not isinstance(new.get("hosts"), list) or not new["hosts"]:
                raise ApiError("config must contain a non-empty hosts list")
            ids = [h.get("id") for h in new["hosts"]]
            if len(set(ids)) != len(ids) or not all(isinstance(i, str) and re.match(r"^[a-z0-9][a-z0-9-]*$", i) for i in ids):
                raise ApiError("host ids must be unique lowercase slugs")
            tmp = CFG_PATH + ".tmp"
            json.dump(new, open(tmp, "w"), indent=2)
            if os.path.exists(CFG_PATH):
                os.replace(CFG_PATH, CFG_PATH + ".bak")
            os.replace(tmp, CFG_PATH)
            load_cfg()
            start_hosts()
            gw_configure()
            log_event("info", None, "CONFIGURATION UPDATED — collectors restarted")
            HUB.publish("reload", {})
            return {"ok": True}
        raise ApiError("not found", 404)

    def pipe_cmd_stdin(self, hid, cmd):
        self.stream_headers("text/plain; charset=utf-8")
        p = popen_script(hid, cmd, stderr=subprocess.STDOUT)
        fd = p.stdout.fileno()
        try:
            while True:
                r, _, _ = select.select([fd], [], [], 1.0)
                if r:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
                elif p.poll() is not None:
                    break
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            try:
                p.kill()
            except Exception:
                pass
        return None

    def clean_spec(self, hid, b, existing=None):
        rt = b.get("runtime") or (existing and existing["spec"]["runtime"])
        if rt not in SCHEMAS:
            raise ApiError("runtime must be one of %s" % ", ".join(SCHEMAS))
        model = b.get("model") or (existing and existing["spec"]["model"]) or {}
        if not model.get("path") and not model.get("key"):
            raise ApiError("model path or key required")
        name = (b.get("name") or model.get("name") or "model").strip()[:60]
        did = b.get("id") or "%s-%s" % (slug(name), uuid.uuid4().hex[:4])
        if not ID_RE.match(did):
            raise ApiError("bad deployment id")
        sch = SCHEMAS[rt]
        opts = {}
        raw = b.get("opts") or {}
        for f in sch["fields"]:
            v = raw.get(f["k"], f["default"])
            if f["type"] == "int":
                try:
                    v = int(v)
                except (TypeError, ValueError):
                    raise ApiError("%s must be a number" % f["label"])
                if "min" in f and v < f["min"] or "max" in f and v > f["max"]:
                    raise ApiError("%s out of range" % f["label"])
            elif f["type"] == "bool":
                v = bool(v)
            elif f["type"] == "enum":
                if v not in f["options"]:
                    raise ApiError("bad %s" % f["label"])
            else:
                v = str(v or "")
            opts[f["k"]] = v
            if f["type"] == "vision" and raw.get(f["k"] + "_host"):
                opts[f["k"] + "_host"] = raw[f["k"] + "_host"]
        gpus = b.get("gpus")
        if gpus is not None:
            gpus = sorted({int(g) for g in gpus})
        try:
            shlex.split(b.get("extra") or "")
        except ValueError as e:
            raise ApiError("extra args: %s" % e)
        env = b.get("env") or {}
        if not isinstance(env, dict):
            raise ApiError("env must be an object")
        return {"id": did, "name": name, "runtime": rt,
                "model": {"key": model.get("key"), "name": model.get("name") or name, "path": model.get("path"),
                          "size": model.get("size")},
                "port": int(b.get("port") or sch["port"]), "bind": b.get("bind") or "0.0.0.0", "gpus": gpus,
                "opts": opts, "extra": b.get("extra") or "", "env": {str(k): str(v) for k, v in env.items()},
                "autostart": bool(b.get("autostart", False)), "restart": bool(b.get("restart", True)),
                "created": (existing["spec"].get("created") if existing else time.time()), "updated": time.time()}


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64


def main():
    load_cfg()
    try:
        for l in open(os.path.join(STATE_DIR, "events.jsonl")).readlines()[-150:]:
            EVENTS.append(json.loads(l))
    except Exception:
        pass
    start_hosts()
    gw_configure()
    threading.Thread(target=alert_loop, daemon=True).start()
    threading.Thread(target=trend_saver, daemon=True).start()
    bind, port = CFG.get("bind", "127.0.0.1"), int(os.environ.get("LABCTL_PORT", CFG.get("port", 7700)))
    srv = Server((bind, port), Handler)
    print("LAB//CONTROL online → http://%s:%d" % ("localhost" if bind in ("127.0.0.1", "0.0.0.0") else bind, port), flush=True)
    log_event("info", None, "CONTROL DECK ONLINE — %d nodes configured" % len(CFG["hosts"]))
    if GW.listen:
        print("balancer → %s  (%s)" % (GW.url(), ", ".join(GW.listen)), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
