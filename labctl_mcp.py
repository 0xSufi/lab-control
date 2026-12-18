#!/usr/bin/env python3
"""LAB//CONTROL — MCP server.

Gives MCP clients (Claude Code, Claude Desktop, any agent) the same controls as the console:
see the hardware, serve / move / reconfigure models, drive the balancer, run link and drive tests.

  python3 labctl_mcp.py [--access read|operate|admin] [--url http://127.0.0.1:7700]

stdio transport, standard library only.  It opens no port: it calls the console's HTTP API on
this machine, so the console (lab-control.service) has to be running.

Access levels (flag or LABCTL_MCP_ACCESS, default "operate"):
  read     look only
  operate  + deploy / start / stop / move engines, install runtimes, balancer, link and drive tests
  admin    + containers, services the console did not start, GPU power caps, shell commands, power
"""
import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
VERSION = "1.0.0"
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
TIERS = ("read", "operate", "admin")
MAX_WAIT = 600

URL = "http://127.0.0.1:7700"
TOKEN = ""
ACCESS = "operate"


class ToolError(Exception):
    pass


# ───────────────────────────── console API ─────────────────────────────
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))      # never proxy a loopback call


def api(path, body=None, timeout=30, raw=False):
    hd = {"X-Labctl": "1", "X-Labctl-Client": "mcp", "Accept": "application/json"}
    if TOKEN:
        hd["X-Labctl-Token"] = TOKEN
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        hd["Content-Type"] = "application/json"
    req = urllib.request.Request(URL + path, data=data, headers=hd, method="POST" if data is not None else "GET")
    try:
        with _opener.open(req, timeout=timeout) as r:
            out = r.read()
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")
        try:
            txt = json.loads(txt).get("error") or txt
        except Exception:
            pass
        raise ToolError("console refused: %s" % (txt.strip()[:500] or "HTTP %d" % e.code))
    except (urllib.error.URLError, OSError) as e:
        raise ToolError("console unreachable at %s (%s) — is it running?  systemctl --user status lab-control"
                        % (URL, getattr(e, "reason", e)))
    if raw:
        return out.decode("utf-8", "replace")
    try:
        return json.loads(out or b"{}")
    except ValueError:
        raise ToolError("console sent a reply that is not JSON: %s" % out[:200].decode("utf-8", "replace"))


_state = {"t": 0.0, "v": None}
_state_lock = threading.Lock()


def state(fresh=False):
    with _state_lock:
        if fresh or not _state["v"] or time.time() - _state["t"] > 2:
            _state["v"] = api("/api/state")
            _state["t"] = time.time()
        return _state["v"]


# ───────────────────────────── helpers ─────────────────────────────
def gb(b):
    return None if b is None else round(b / 1e9, 1 if b >= 1e10 else 2)


def mib_gb(m):
    return None if m is None else round(m / 1024.0, 1)


def span(secs):
    secs = int(max(secs, 0))
    d, r = divmod(secs, 86400)
    h, r = divmod(r, 3600)
    m, s = divmod(r, 60)
    return "%dd %dh" % (d, h) if d else "%dh %dm" % (h, m) if h else "%dm %ds" % (m, s) if m else "%ds" % s


def stamp(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else None


def clean(d):
    """Drop empty values so replies stay short."""
    return {k: v for k, v in d.items() if v not in (None, "", [], {})}


def render(v, ind=0, width=150):
    """JSON laid out to cost few tokens: whatever fits on a line shares it. Still valid JSON."""
    flat = json.dumps(v, ensure_ascii=False, separators=(", ", ": "))
    if len(flat) + ind <= width or not isinstance(v, (dict, list)) or not v:
        return flat
    pad = " " * (ind + 1)
    if isinstance(v, dict):
        items = ["%s: %s" % (json.dumps(k, ensure_ascii=False), render(x, ind + 1, width)) for k, x in v.items()]
    else:
        items = [render(x, ind + 1, width) for x in v]
    rows, cur = [], ""
    for it in items:                                  # pack short items together, give long ones their own rows
        if "\n" in it or len(it) + ind + 1 > width:
            if cur:
                rows.append(cur)
            rows.append(it)
            cur = ""
        elif cur and len(cur) + len(it) + 2 + ind + 1 <= width:
            cur += ", " + it
        else:
            if cur:
                rows.append(cur)
            cur = it
    if cur:
        rows.append(cur)
    o, c = ("{", "}") if isinstance(v, dict) else ("[", "]")
    return o + "\n" + ",\n".join(pad + r for r in rows) + "\n" + " " * ind + c


def hosts_cfg(s):
    return {h["id"]: h for h in s["cfg"]["hosts"]}


def resolve_host(s, ref, online=False):
    if not ref:
        raise ToolError("host is required — one of: %s" % ", ".join(hosts_cfg(s)))
    r = str(ref).strip().lower()
    for h in s["cfg"]["hosts"]:
        if r in (h["id"].lower(), (h.get("callsign") or "").lower(), (h.get("label") or "").lower(), (h.get("addr") or "")):
            if online and not s["hosts"][h["id"]]["online"]:
                raise ToolError("%s is offline: %s" % (h["id"], s["hosts"][h["id"]].get("err") or "no uplink"))
            return h["id"]
    raise ToolError("unknown host %r — one of: %s" % (ref, ", ".join(hosts_cfg(s))))


def host_of(s, hid, part):
    return (s["hosts"][hid].get(part) or {})


def gpu_rec(g):
    return clean({"index": g.get("i"), "name": g.get("name"), "vram_used_gb": mib_gb(g.get("mu")), "vram_total_gb": mib_gb(g.get("mt")),
                  "memory": None if g.get("mt") else "shared with system RAM (unified memory)",
                  "util_pct": g.get("u"), "temp_c": g.get("temp"), "watts": None if g.get("pw") is None else round(g["pw"]),
                  "power_limit_w": g.get("pl"), "fan_pct": g.get("fan")})


def engine_url(hc, port, bind):
    if bind in ("127.0.0.1", "localhost", "::1"):
        return "http://127.0.0.1:%d/v1 (loopback only, on %s)" % (port, hc["id"])
    return "http://%s:%d/v1" % (hc["addr"], port)


def dep_rec(s, hid, d, full=False):
    sp = d["spec"]
    r = {"id": sp["id"], "name": sp["name"], "host": hid, "runtime": sp["runtime"], "state": d.get("state"), "managed": True,
         "port": sp["port"], "url": engine_url(hosts_cfg(s)[hid], sp["port"], sp.get("bind")), "serves": d.get("served"),
         "gpus": d.get("gpus") or sp.get("gpus"), "vram_gb": mib_gb(d.get("vram")), "ram_gb": gb(d.get("rss")),
         "up_for": span(time.time() - d["since"]) if d.get("since") and d.get("state") in ("online", "loading") else None,
         "starts_at_boot": bool(d.get("enabled")), "crash_looping": d.get("crashloop") or None}
    if full:
        r.update(model=sp["model"].get("name"), model_path=sp["model"].get("path"), options=sp.get("opts"), extra_args=sp.get("extra"),
                 env=sp.get("env"), command=sp.get("cmd"), restarts=d.get("restarts") or None, unit="labctl-%s.service" % sp["id"])
    return clean(r)


def external_engines(s, hid):
    sv = host_of(s, hid, "slow").get("serving") or []
    pids = {x.get("pid") for x in sv}
    out = []
    for x in sv:
        if x.get("managed") or x.get("ppid") in pids or x.get("rt") == "strata-engine":
            continue
        out.append(clean({"name": x.get("alias") or x.get("model"), "host": hid, "runtime": x.get("rt"), "state": x.get("health"),
                          "managed": False, "port": x.get("port"),
                          "url": engine_url(hosts_cfg(s)[hid], x["port"], x.get("bind")) if x.get("port") else None,
                          "serves": x.get("served"), "vram_gb": mib_gb(x.get("vram")), "ram_gb": gb(x.get("rss")), "pid": x.get("pid"),
                          "unit": x.get("unit"), "unit_scope": x.get("scope") if x.get("unit") else None,
                          "note": "started outside the console — leave it alone unless the user asks"}))
    return out


def all_engines(s, host=None, full=False):
    out = []
    for hid in ([host] if host else list(hosts_cfg(s))):
        out += [dep_rec(s, hid, d, full) for d in host_of(s, hid, "slow").get("deps") or []]
        out += external_engines(s, hid)
    return out


def find_engine(s, ref, host=None):
    """A console-managed engine by id or name → (host id, deployment)."""
    if not ref:
        raise ToolError("engine_id is required — see list_engines")
    r = str(ref).strip()
    cands = [(hid, d) for hid in ([host] if host else list(hosts_cfg(s))) for d in host_of(s, hid, "slow").get("deps") or []]
    hit = [c for c in cands if c[1]["spec"]["id"] == r] or [c for c in cands if c[1]["spec"]["name"].lower() == r.lower()] \
        or [c for c in cands if r.lower() in c[1]["spec"]["name"].lower()]
    if len(hit) == 1:
        return hit[0]
    if hit:
        raise ToolError("%r matches several engines: %s — pass the id" % (ref, ", ".join("%s on %s" % (d["spec"]["id"], h) for h, d in hit)))
    ext = [e for e in all_engines(s, host) if not e.get("managed") and r.lower() in str(e.get("name", "")).lower()]
    if ext:
        raise ToolError("%r was started outside the console (unit %s on %s), so engine tools cannot act on it. "
                        "service_action (admin access) can." % (ref, ext[0].get("unit") or "pid %s" % ext[0].get("pid"), ext[0]["host"]))
    raise ToolError("no console-managed engine matches %r — see list_engines" % ref)


def find_model(s, ref):
    if not ref:
        raise ToolError("model is required — see list_models")
    r = str(ref).strip()
    rl = r.lower()

    def title(m):
        return ((m.get("meta") or {}).get("title") or "").lower()

    def match(ms):
        return [m for m in ms if m["key"] == r] or [m for m in ms if m["name"].lower() == rl] or [m for m in ms if title(m) == rl] \
            or [m for m in ms if rl in m["name"].lower() or rl in title(m)]
    hit = match([m for m in s["models"] if m.get("runtimes")])
    if len(hit) == 1:
        return hit[0]
    if hit:
        raise ToolError("%r matches several models — pass one exact key: %s" % (ref, "; ".join(m["key"] for m in hit[:12])))
    aux = match([m for m in s["models"] if not m.get("runtimes")])
    if aux:
        raise ToolError("%s is a %s file — it is used by another model and cannot be served on its own" % (aux[0]["name"], aux[0].get("role") or "support"))
    raise ToolError("no model matches %r — see list_models" % ref)


def model_rec(m):
    meta = m.get("meta") or {}
    return clean({"name": m["name"], "key": m["key"], "title": meta.get("title"), "kind": m.get("kind"),
                  "role": m.get("role") if m.get("role") != "model" else None, "size_gb": gb(m.get("size")), "quant": m.get("quant"),
                  "params": meta.get("params"), "context": m.get("ctx") or meta.get("ctx"), "vision": m.get("vision") or None,
                  "runtimes": m.get("runtimes"), "on_nodes": sorted(m.get("loc") or {})})


def free_port(s, hid, start):
    slow = host_of(s, hid, "slow")
    used = {int(p) for p in (slow.get("ports") or {})} | {int(d["spec"]["port"]) for d in slow.get("deps") or []}
    p = max(int(start), 1024)
    while p in used:
        p += 1
    return p


def check_options(s, rt, opts):
    fields = {f["k"]: f for f in s["schemas"][rt]["fields"]}
    bad = [k for k in (opts or {}) if k not in fields and not (k.endswith("_host") and k[:-5] in fields)]
    if bad:
        raise ToolError("unknown option%s for %s: %s — valid: %s (see runtime_options)"
                        % ("s" if len(bad) > 1 else "", rt, ", ".join(bad), ", ".join(fields)))
    return dict(opts or {})


def bind_addr(v, default="0.0.0.0"):
    if v in (None, ""):
        return default
    if v in ("lan", "0.0.0.0"):
        return "0.0.0.0"
    if v in ("loopback", "local", "127.0.0.1", "localhost"):
        return "127.0.0.1"
    raise ToolError("bind must be 'lan' or 'loopback'")


def wait_secs(a, default=50):
    try:
        return min(max(float(a.get("wait_seconds", default)), 0), MAX_WAIT)
    except (TypeError, ValueError):
        raise ToolError("wait_seconds must be a number")


def task_rec(t, lines=12):
    log = t.get("log") or t.get("tail") or []
    end = t.get("ended") or time.time()
    return clean({"task_id": t["id"], "title": t.get("title"), "host": t.get("host"), "status": t.get("status"), "step": t.get("step"),
                  "progress_pct": None if t.get("progress") is None else round(100 * t["progress"]),
                  "error": t.get("detail") if t.get("status") == "failed" else None,
                  "elapsed": span(end - t["started"]) if t.get("started") else None, "log_tail": log[-lines:] if lines else None})


def wait_task(ctx, tid, secs, lines=12):
    """Follow a console task; returns its record (status 'running' if it outlives the wait)."""
    end = time.time() + secs
    last = None
    while True:
        t = api("/api/task?id=" + urllib.parse.quote(tid))
        if t.get("status") != "running":
            return task_rec(t, lines)
        mark = (t.get("step"), t.get("progress"))
        if mark != last:
            last = mark
            ctx.progress(t.get("step") or t.get("title") or "working", t.get("progress"))
        if time.time() >= end or ctx.cancelled.is_set():
            r = task_rec(t, lines)
            r["note"] = ("still running in the console — call task_status with this task_id (wait_seconds up to %d) "
                         "to follow it; cancel_task stops it" % MAX_WAIT)
            return r
        time.sleep(1.0)


# ───────────────────────────── tool registry ─────────────────────────────
TOOLS = {}
HOST = {"type": "string", "description": "Node id (workstation, server, spark, workstation3) or callsign (WS-01, SRV-02, SPK-03, WS-04)."}
WAIT = {"type": "number", "description": "Seconds to wait for the job before returning (default 50, max %d). "
                                          "If it is still running you get a task_id to follow with task_status." % MAX_WAIT}


def tool(name, desc, props=None, required=(), tier="read", title=None, destructive=False, idempotent=False):
    def deco(fn):
        ro = tier == "read"
        TOOLS[name] = {"fn": fn, "tier": tier, "spec": {
            "name": name, "title": title or name.replace("_", " ").capitalize(), "description": " ".join(desc.split()),
            "inputSchema": {"type": "object", "properties": props or {}, "required": list(required)},
            "annotations": {"title": title or name.replace("_", " ").capitalize(), "readOnlyHint": ro,
                            "destructiveHint": bool(destructive) and not ro, "idempotentHint": ro or idempotent, "openWorldHint": False}}}
        return fn
    return deco


def allowed(name):
    return TIERS.index(TOOLS[name]["tier"]) <= TIERS.index(ACCESS)


# ═════════════════════════════ read tools ═════════════════════════════
@tool("lab_overview", """Start here. One compact picture of the whole lab: every node (online, CPU, memory, GPUs, power),
      every engine serving a model, the balancer address, alerts and running jobs.""", title="Lab overview")
def lab_overview(a, ctx):
    s = state()
    nodes, tot = [], {"threads": 0, "busy_threads": 0.0, "cpu_watts": 0.0, "gpu_watts": 0.0, "vram_used_gb": 0.0, "vram_total_gb": 0.0,
                      "ram_used_gb": 0.0, "ram_total_gb": 0.0}
    for hc in s["cfg"]["hosts"]:
        hid = hc["id"]
        h = s["hosts"][hid]
        inv, fast = h.get("inv") or {}, h.get("fast") or {}
        n = {"id": hid, "callsign": hc.get("callsign"), "role": hc.get("role"), "addr": hc.get("addr"), "online": h["online"]}
        if not h["online"]:
            n["error"] = h.get("err") or "no uplink"
            n["last_seen"] = stamp(h.get("last"))
            nodes.append(clean(n))
            continue
        mem = fast.get("mem") or {}
        gpus = [gpu_rec(g) for g in fast.get("gpus") or []]
        thr = inv.get("threads") or len(fast.get("cores") or [])
        n.update(cpu="%s · %s threads" % (inv.get("cpu"), thr), arch=inv.get("arch"), cpu_pct=fast.get("cpu"),
                 load_1m=(fast.get("load") or [None])[0], cpu_watts=fast.get("cpw"),
                 ram_used_gb=gb(mem.get("total", 0) - mem.get("avail", 0)), ram_total_gb=gb(mem.get("total")),
                 gpus=[{k: g[k] for k in ("index", "name", "vram_used_gb", "vram_total_gb", "memory", "util_pct", "watts") if k in g} for g in gpus],
                 engines=[{k: e[k] for k in ("id", "name", "runtime", "state", "port", "managed") if k in e} for e in all_engines(s, hid)],
                 alerts=sum(1 for x in s["alerts"] if x.get("host") == hid) or None)
        nodes.append(clean(n))
        tot["threads"] += thr or 0
        tot["busy_threads"] += (fast.get("cpu") or 0) * (thr or 0) / 100.0
        tot["cpu_watts"] += fast.get("cpw") or 0
        tot["gpu_watts"] += sum(g.get("watts") or 0 for g in gpus)
        tot["vram_used_gb"] += sum(g.get("vram_used_gb") or 0 for g in gpus)
        tot["vram_total_gb"] += sum(g.get("vram_total_gb") or 0 for g in gpus)
        tot["ram_used_gb"] += n.get("ram_used_gb") or 0
        tot["ram_total_gb"] += n.get("ram_total_gb") or 0
    gw = s["gw"]
    return {"lab": s["cfg"].get("name"), "time": stamp(s["now"]), "access": ACCESS,
            "fleet": {k: round(v, 1) for k, v in tot.items()}, "nodes": nodes,
            "balancer": clean({"enabled": gw.get("enabled"), "url": gw.get("url"), "needs_key": gw.get("key") or None,
                               "strategy": gw.get("strategy"), "error": gw.get("listen_err"),
                               "models": {p["model"]: "%d live" % p["live"] if p["live"] else "no reachable engine" for p in gw.get("pools") or []}}),
            "alerts": [clean({"level": x.get("level"), "host": x.get("host"), "msg": x.get("msg")}) for x in s["alerts"]],
            "running_jobs": [task_rec(t, 0) for t in s["tasks"] if t.get("status") == "running"]}


SECTIONS = ("hardware", "gpus", "engines", "network", "storage", "processes", "containers", "runtimes")


@tool("node_details", """Everything the console knows about one node. Pick sections to keep the reply small:
      hardware (CPU, memory, OS, pressure), gpus (cards and what is using them), engines (model servers, full config),
      network (interfaces, negotiated vs. supported speed, latency, measured throughput, listening ports),
      storage (drives, SMART health, volumes, live I/O, measured read speed), processes (top by CPU and memory),
      containers (Docker), runtimes (llama.cpp / ds4 / Strata / Jev installs).""",
      {"host": HOST, "sections": {"type": "array", "items": {"type": "string", "enum": list(SECTIONS)},
                                  "description": "Default: hardware, gpus, engines."},
       "limit": {"type": "integer", "description": "Rows for the processes section (default 12)."}}, ["host"], title="Node details")
def node_details(a, ctx):
    s = state()
    hid = resolve_host(s, a.get("host"))
    hc, h = hosts_cfg(s)[hid], s["hosts"][hid]
    inv, fast, slow = h.get("inv") or {}, h.get("fast") or {}, h.get("slow") or {}
    want = a.get("sections") or ["hardware", "gpus", "engines"]
    bad = [x for x in want if x not in SECTIONS]
    if bad:
        raise ToolError("unknown section %s — choose from %s" % (", ".join(bad), ", ".join(SECTIONS)))
    out = {"id": hid, "callsign": hc.get("callsign"), "role": hc.get("role"), "addr": hc.get("addr"), "online": h["online"]}
    if not h["online"]:
        out["error"] = h.get("err") or "no uplink"
        out["last_seen"] = stamp(h.get("last"))
        out["note"] = "node is offline — figures below are the last ones received" if inv else "node is offline and was never seen"
    if "hardware" in want:
        mem, ci = fast.get("mem") or {}, inv.get("cpuinfo") or {}
        out["hardware"] = clean({
            "system": inv.get("product") or inv.get("board"), "os": inv.get("os"), "kernel": inv.get("kernel"), "arch": inv.get("arch"),
            "uptime": span(time.time() - inv["boot"]) if inv.get("boot") else None,
            "cpu": inv.get("cpu"), "sockets": inv.get("sockets"), "cores": inv.get("cores"), "threads": inv.get("threads"),
            "cpu_pct": fast.get("cpu"), "load": fast.get("load"), "cpu_watts": fast.get("cpw"), "cpu_temp_c": fast.get("temp"),
            "cpu_mhz_now": fast.get("freq"), "cpu_mhz_max": ci.get("fmax"), "governor": ci.get("gov"),
            "cpu_power_sensor": None if ci.get("rapl") else "none on this machine",
            "ram_total_gb": gb(mem.get("total")), "ram_available_gb": gb(mem.get("avail")), "ram_cache_gb": gb(mem.get("cache")),
            "swap_used_gb": gb(mem.get("swt", 0) - mem.get("swf", 0)) if mem.get("swt") else None, "swap_total_gb": gb(mem.get("swt")),
            "runnable_tasks": fast.get("run"), "blocked_on_io": fast.get("blk"), "io_pressure": slow.get("psi"),
            "passwordless_sudo": inv.get("sudo"), "cuda_compiler": inv.get("nvcc") or None})
    if "gpus" in want:
        apps = slow.get("gpu_apps") or []
        out["gpus"] = [dict(gpu_rec(g), processes=[clean({"pid": x.get("pid"), "name": x.get("name"), "vram_gb": mib_gb(x.get("mem"))})
                                                     for x in apps if x.get("gpu") == g.get("i")]) for g in fast.get("gpus") or []]
    if "engines" in want:
        out["engines"] = [dep_rec(s, hid, d, True) for d in slow.get("deps") or []] + external_engines(s, hid)
    if "network" in want:
        net = inv.get("net") or {}
        ifs = []
        for i in net.get("ifaces") or []:
            sup = max(i.get("supported") or [0]) or None
            ifs.append(clean({"name": i.get("name"), "kind": i.get("kind"), "state": i.get("state"), "addresses": i.get("ips"),
                              "speed_mbps": i.get("speed"), "max_supported_mbps": sup,
                              "below_capability": True if sup and i.get("speed") and i["speed"] < sup else None,
                              "link_partner_mbps": max(i.get("partner") or [0]) or None, "duplex": i.get("duplex"), "mtu": i.get("mtu"),
                              "adapter": i.get("model"), "driver": i.get("driver"), "default_route": i.get("default") or None,
                              "wake_on_lan": i.get("wol")}))
        ports = slow.get("ports") or {}
        tests = {k: clean({"mbps": v.get("mbps"), "retransmits": v.get("retrans"), "rtt_ms": round(v["rtt_us"] / 1000.0, 2) if v.get("rtt_us") else None,
                           "ok": v.get("ok"), "error": v.get("err"), "measured": stamp(v.get("ts"))})
                 for k, v in (s.get("nettests") or {}).items() if hid in k.split(">")}
        out["network"] = clean({"interfaces": ifs, "gateway": net.get("gw"), "rx_bytes_s": fast.get("rx"), "tx_bytes_s": fast.get("tx"),
                                "ping_ms": {"gateway" if k == "_gw" else k: clean({"avg": v.get("avg"), "jitter": v.get("jit"), "loss_pct": v.get("loss")})
                                            for k, v in (slow.get("rtt") or {}).items()},
                                "measured_throughput": tests,
                                "listening_ports": {"lan": sorted(int(p) for p, pub in ports.items() if pub),
                                                    "loopback_only": sorted(int(p) for p, pub in ports.items() if not pub)}})
    if "storage" in want:
        st = inv.get("storage") or {}
        io, dt = slow.get("io") or {}, s.get("disktests") or {}
        drives = []
        for d in st.get("drives") or []:
            sm = {k: v for k, v in (d.get("smart") or {}).items() if isinstance(v, (int, float, str, bool)) and v not in ("", None) and k not in ("ts", "form", "fw")}
            t, live = dt.get("%s:%s" % (hid, d["name"])) or {}, io.get(d["name"]) or {}
            drives.append(clean({"name": d["name"], "model": d.get("model"), "kind": d.get("kind"), "size_gb": gb(d.get("size")),
                                 "mounts": d.get("mounts") or [m for p in d.get("parts") or [] for m in p.get("mounts") or []],
                                 "smart": sm, "read_bytes_s": live.get("r"), "write_bytes_s": live.get("w"), "busy_pct": live.get("ut"),
                                 "measured": clean({"seq_read_mb_s": t.get("seq"), "random_iops": t.get("iops"), "latency_us": t.get("lat_us"),
                                                    "when": stamp(t.get("ts"))})}))
        vols = [clean({"mount": v.get("mnt"), "device": v.get("src") or v.get("dev"), "fs": v.get("fs"), "total_gb": gb(v.get("total")),
                       "free_gb": gb(v.get("free")), "used_pct": round(100 * (1 - v["free"] / v["total"])) if v.get("total") else None,
                       "read_only": v.get("ro") or None, "remote": v.get("remote") or None}) for v in slow.get("disks") or []]
        out["storage"] = clean({"drives": drives, "volumes": vols, "raid": st.get("md"),
                                "top_io": [clean({"pid": x.get("pid"), "name": x.get("name"), "read_bytes_s": x.get("r"), "write_bytes_s": x.get("w")})
                                           for x in (slow.get("iotop") or [])[:8]]})
    if "processes" in want:
        n = min(max(int(a.get("limit") or 12), 1), 60)
        procs = slow.get("procs") or []

        def rec(p):
            return clean({"pid": p.get("pid"), "name": p.get("name"), "user": p.get("user"), "cpu_pct": p.get("cpu"), "ram_gb": gb(p.get("rss")),
                          "threads": p.get("thr"), "group": p.get("grp"), "cmd": (p.get("cmd") or "")[:160]})
        out["processes"] = {"note": "cpu_pct is per-thread: 100 = one full thread",
                            "by_cpu": [rec(p) for p in sorted(procs, key=lambda p: -(p.get("cpu") or 0))[:n]],
                            "by_memory": [rec(p) for p in sorted(procs, key=lambda p: -(p.get("rss") or 0))[:n]]}
    if "containers" in want:
        out["containers"] = [clean({"name": c.get("name"), "image": c.get("image"), "state": c.get("state"), "status": c.get("status"),
                                    "ports": c.get("ports")}) for c in slow.get("docker") or []]
    if "runtimes" in want:
        out["runtimes"] = {k: clean({kk: vv for kk, vv in v.items() if kk not in ("configs", "builds", "checkouts")})
                           for k, v in (inv.get("runtimes") or {}).items()}
    return out


@tool("list_models", """The model catalogue (the console's ARMORY): every set of weights found on any node, which runtimes can serve it
      and which nodes already hold it. A model that is not on the target node is copied there during deploy_model.""",
      {"search": {"type": "string", "description": "Case-insensitive text to match in the name or title."},
       "runtime": {"type": "string", "enum": ["llamacpp", "ds4", "strata", "jev"]},
       "host": dict(HOST, description="Only models already on this node.")}, title="List models")
def list_models(a, ctx):
    s = state()
    ms = s["models"]
    if a.get("host"):
        hid = resolve_host(s, a["host"])
        ms = [m for m in ms if hid in (m.get("loc") or {})]
    if a.get("runtime"):
        ms = [m for m in ms if a["runtime"] in (m.get("runtimes") or [])]
    if a.get("search"):
        q = a["search"].lower()
        ms = [m for m in ms if q in m["name"].lower() or q in ((m.get("meta") or {}).get("title") or "").lower()]
    return {"count": len(ms), "models": [model_rec(m) for m in sorted(ms, key=lambda m: m["name"].lower())]}


@tool("list_engines", """Model servers across the lab. managed=true engines were deployed by the console and can be driven with
      engine_action / reconfigure_engine / migrate_engine. managed=false ones were started some other way and are only reported.""",
      {"host": HOST, "details": {"type": "boolean", "description": "Include options, command line and environment."}}, title="List engines")
def list_engines(a, ctx):
    s = state()
    hid = resolve_host(s, a["host"]) if a.get("host") else None
    e = all_engines(s, hid, bool(a.get("details")))
    return {"count": len(e), "engines": e, "balancer_url": s["gw"].get("url") if s["gw"].get("enabled") else None}


@tool("runtime_options", """The settings each runtime accepts in deploy_model / reconfigure_engine `options`, with defaults and ranges,
      plus where each runtime is installed.""",
      {"runtime": {"type": "string", "enum": ["llamacpp", "ds4", "strata", "jev"]}}, title="Runtime options")
def runtime_options(a, ctx):
    s = state()
    out = {}
    for rt, sch in s["schemas"].items():
        if a.get("runtime") and rt != a["runtime"]:
            continue
        inst = {hid: bool(((host_of(s, hid, "inv").get("runtimes") or {}).get(rt) or {}).get("installed")) for hid in hosts_cfg(s)}
        out[rt] = {"label": sch["label"], "default_port": sch["port"], "installed_on": [h for h, v in inst.items() if v],
                   "not_installed_on": [h for h, v in inst.items() if not v],
                   "options": [clean({"key": f["k"], "label": f["label"], "type": f["type"], "default": f.get("default"), "min": f.get("min"),
                                      "max": f.get("max"), "choices": f.get("options"), "help": f.get("help")}) for f in sch["fields"]]}
    return out


@tool("balancer_status", """The central load balancer: its address, routing strategy, and for every model name the engines behind it
      with health, in-flight requests, speed and the reason an engine is not being used. Clients send OpenAI-style requests to
      the balancer URL with `model` set to one of the names here.""", title="Balancer status")
def balancer_status(a, ctx):
    g = state()["gw"]
    tot = g.get("total") or {}
    pools = []
    for p in g.get("pools") or []:
        pools.append({"model": p["model"], "live_engines": p["live"], "engines": [
            clean({"backend": b.get("id"), "host": b.get("host"), "port": b.get("port"), "runtime": b.get("rt"), "state": b.get("state"),
                   "in_rotation": bool(b.get("usable")) and not b.get("disabled"), "why_not": b.get("why"),
                   "drained": b.get("disabled") or None, "ejected": b.get("ejected") or None, "managed": b.get("managed"),
                   "engine_id": b.get("dep"), "in_flight": b.get("inflight"), "slots": b.get("slots"), "requests": b.get("req"),
                   "errors": b.get("err"), "first_token_ms": b.get("ttfb"), "tokens_per_s": b.get("tps")}) for b in p.get("backends") or []]})
    return clean({"enabled": g.get("enabled"), "url": g.get("url"), "listening_on": g.get("listen"), "error": g.get("listen_err"),
                  "exposure": g.get("bind"), "needs_key": bool(g.get("key")), "strategy": g.get("strategy"),
                  "strategies": g.get("strategies"), "in_flight": g.get("inflight"), "requests_per_min": g.get("rpm"),
                  "errors_per_min": g.get("epm"), "tokens_per_min": g.get("tpm"),
                  "totals": clean({"requests": tot.get("req"), "errors": tot.get("err"), "retries": tot.get("retries"), "tokens": tot.get("tokens"),
                                   "counting_since": stamp(tot.get("since"))}), "pools": pools,
                  "recent_requests": (g.get("recent") or [])[-10:]})


@tool("recent_events", "The operations log (deploys, stops, failures, alerts raised and cleared) and the alerts standing right now.",
      {"limit": {"type": "integer", "description": "Newest N events (default 30, max 150)."}, "host": HOST,
       "level": {"type": "string", "enum": ["info", "ok", "warn", "crit"], "description": "Only this level."}}, title="Recent events")
def recent_events(a, ctx):
    s = state()
    hid = resolve_host(s, a["host"]) if a.get("host") else None
    ev = [e for e in s["events"] if (not hid or e.get("host") == hid) and (not a.get("level") or e.get("level") == a["level"])]
    n = min(max(int(a.get("limit") or 30), 1), 150)
    return {"alerts": [clean({"level": x.get("level"), "host": x.get("host"), "msg": x.get("msg")}) for x in s["alerts"]
                       if (not hid or x.get("host") == hid) and (not a.get("level") or x.get("level") == a["level"])],
            "events": [clean({"time": stamp(e["ts"]), "level": e.get("level"), "host": e.get("host"), "msg": e.get("msg")}) for e in ev[-n:]]}


TREND = ("cpu_pct", "cpu_watts", "gpu_watts", "load_1m", "ram_pct", "disk_mb_s", "net_mbit_s")


def trend_row(p):
    return p[:6] + [None if p[6] is None else round(p[6] / 1e6, 1), None if p[7] is None else round(p[7] * 8 / 1e6, 2)]


@tool("metric_history", """Per-node history at one-minute resolution, up to 12 hours back: CPU %, CPU watts, GPU watts, load,
      memory %, disk and network throughput. Returns average / peak / latest per node, and the series itself on request.""",
      {"host": HOST, "minutes": {"type": "integer", "description": "How far back (default 60, max 720)."},
       "series": {"type": "boolean", "description": "Also return the points, thinned to about 30 per node."}}, title="Metric history")
def metric_history(a, ctx):
    s = state()
    mins = min(max(int(a.get("minutes") or 60), 1), 720)
    cut = time.time() - mins * 60
    out = {}
    for hid in ([resolve_host(s, a["host"])] if a.get("host") else list(hosts_cfg(s))):
        pts = [trend_row(p) for p in s["hosts"][hid].get("trend") or [] if p[0] >= cut]
        if not pts:
            out[hid] = {"points": 0}
            continue
        r = {"points": len(pts), "from": stamp(pts[0][0]), "to": stamp(pts[-1][0])}
        for i, name in enumerate(TREND, 1):
            v = [p[i] for p in pts if p[i] is not None]
            r[name] = {"avg": round(sum(v) / len(v), 2 if name == "net_mbit_s" else 1), "peak": max(v), "latest": v[-1]} if v else "not measured on this node"
        if a.get("series"):
            step = max(len(pts) // 30, 1)
            r["columns"] = ["time"] + list(TREND)
            r["series"] = [[time.strftime("%H:%M", time.localtime(p[0]))] + p[1:8] for p in pts[::step]]
        out[hid] = r
    return out


@tool("task_status", """Long jobs (deploys, installs, migrations, tests) run as console tasks. With a task_id: that task's status and log,
      optionally waiting for it to finish. Without: every recent task.""",
      {"task_id": {"type": "string"}, "wait_seconds": dict(WAIT, description="Seconds to wait for it to finish (default 0, max %d)." % MAX_WAIT),
       "log_lines": {"type": "integer", "description": "Log lines to return (default 25)."}}, title="Task status")
def task_status(a, ctx):
    if not a.get("task_id"):
        return {"tasks": [task_rec(t, 0) for t in state(True)["tasks"]]}
    return wait_task(ctx, a["task_id"], wait_secs(a, 0), min(max(int(a.get("log_lines") or 25), 1), 500))


@tool("get_logs", """The last lines of a log on a node: a console-managed engine (engine_id), a systemd unit (unit, plus
      user_unit=true for a user unit), or a Docker container (container).""",
      {"host": dict(HOST, description=HOST["description"] + " Not needed with engine_id."),
       "engine_id": {"type": "string"}, "unit": {"type": "string", "description": "systemd unit name, e.g. jev.service"},
       "user_unit": {"type": "boolean", "description": "The unit is a user unit (systemctl --user)."},
       "container": {"type": "string"}, "lines": {"type": "integer", "description": "Default 80, max 1000."}}, title="Get logs")
def get_logs(a, ctx):
    s = state()
    n = min(max(int(a.get("lines") or 80), 1), 1000)
    if a.get("engine_id"):
        hid, d = find_engine(s, a["engine_id"], resolve_host(s, a["host"]) if a.get("host") else None)
        path, what = "/api/logs?" + urllib.parse.urlencode({"host": hid, "id": d["spec"]["id"], "n": n, "follow": 0}), d["spec"]["name"]
    else:
        hid = resolve_host(s, a.get("host"), online=True)
        if a.get("unit"):
            path = "/api/unitlog?" + urllib.parse.urlencode({"host": hid, "unit": a["unit"], "n": n, "follow": 0,
                                                              "scope": "user" if a.get("user_unit") else "system"})
            what = a["unit"]
        elif a.get("container"):
            path, what = "/api/dockerlog?" + urllib.parse.urlencode({"host": hid, "name": a["container"], "n": n, "follow": 0}), a["container"]
        else:
            raise ToolError("pass one of engine_id, unit or container")
    r = api(path, timeout=45)
    return {"host": hid, "source": what, "lines": r.get("lines") or []}


# ═════════════════════════════ operate tools ═════════════════════════════
DEPLOY_PROPS = {
    "host": HOST,
    "model": {"type": "string", "description": "Model name, title or key from list_models (unique part of the name is enough)."},
    "runtime": {"type": "string", "enum": ["llamacpp", "ds4", "strata", "jev"], "description": "Default: the model's native runtime."},
    "port": {"type": "integer", "description": "Default: the runtime's usual port, or the next free one on that node."},
    "bind": {"type": "string", "enum": ["lan", "loopback"],
             "description": "lan (default) = reachable from the network and the balancer; loopback = that node only."},
    "gpus": {"type": "array", "items": {"type": "integer"}, "description": "GPU indexes to use. Default: all on the node. [] = CPU only."},
    "options": {"type": "object", "description": "Runtime settings by key — see runtime_options. Unset keys take their defaults."},
    "name": {"type": "string", "description": "Display name. Default: the model's name."},
    "extra_args": {"type": "string", "description": "Extra command-line arguments appended as written."},
    "env": {"type": "object", "description": "Extra environment variables."},
    "start_at_boot": {"type": "boolean", "description": "Start it again when the node boots (default false)."},
}


def deploy_body(s, a):
    hid = resolve_host(s, a.get("host"), online=True)
    m = find_model(s, a.get("model"))
    rts = m.get("runtimes") or []
    inst = host_of(s, hid, "inv").get("runtimes") or {}
    rt = a.get("runtime") or next((r for r in rts if (inst.get(r) or {}).get("installed")), rts[0] if rts else None)
    if rt not in s["schemas"]:
        raise ToolError("%s cannot be served: no runtime handles a %s file" % (m["name"], m.get("kind")))
    if rts and rt not in rts:
        raise ToolError("%s cannot run on %s — it runs on: %s" % (m["name"], rt, ", ".join(rts)))
    loc = m.get("loc") or {}
    if a.get("port") is not None and not 1024 <= int(a["port"]) <= 65535:
        raise ToolError("port must be between 1024 and 65535")
    body = {"host": hid, "runtime": rt, "name": (a.get("name") or m["name"])[:48],
            "model": {"key": m["key"], "name": m["name"], "size": m.get("size"),
                      "path": (loc.get(hid) or next(iter(loc.values()), {})).get("path")},
            "port": int(a["port"]) if a.get("port") is not None else free_port(s, hid, s["schemas"][rt]["port"]),
            "bind": bind_addr(a.get("bind")), "opts": check_options(s, rt, a.get("options")),
            "extra": a.get("extra_args") or "", "env": a.get("env") or {}, "autostart": bool(a.get("start_at_boot")), "restart": True}
    if a.get("gpus") is not None:
        have = [g.get("i") for g in host_of(s, hid, "fast").get("gpus") or []]
        bad = [g for g in a["gpus"] if g not in have]
        if bad:
            raise ToolError("%s has no GPU %s — it has: %s" % (hid, bad, have or "none"))
        body["gpus"] = [int(g) for g in a["gpus"]]
    return hid, m, body


def preview(s, hid, m, body):
    p = api("/api/preview", body, timeout=30)
    notes = p.get("notes") or []
    return {"host": hid, "model": m["name"], "runtime": body["runtime"], "port": body["port"],
            "bind": "lan" if body["bind"] == "0.0.0.0" else "loopback",
            "gpus": body.get("gpus", "all" if host_of(s, hid, "fast").get("gpus") else "none on this node"),
            "command": p.get("cmd"), "env": p.get("env") or None,
            "blocking": [n["msg"] for n in notes if n.get("level") == "crit"],
            "notes": [n["msg"] for n in notes if n.get("level") != "crit"]}


@tool("preview_deploy", """Dry run of deploy_model: resolves the model and runtime, picks the port, and returns the exact command plus
      what would have to happen first (weights copied between nodes, runtime built) and anything that blocks it. Changes nothing.""",
      DEPLOY_PROPS, ["host", "model"], tier="operate", title="Preview a deploy", idempotent=True)
def preview_deploy(a, ctx):
    s = state()
    hid, m, body = deploy_body(s, a)
    r = preview(s, hid, m, body)
    r["can_deploy"] = not r["blocking"]
    return clean(r) | {"can_deploy": r["can_deploy"]}


@tool("deploy_model", """Serve a model on a node — the same thing as dragging a model card onto a node in the console. Creates a
      systemd user service there, copying the weights and installing the runtime first when needed (that can take minutes for
      large models). Returns the engine's id and URL once it is online; the balancer picks it up by itself.
      Check free VRAM with lab_overview first: a model that does not fit fails at load.""",
      dict(DEPLOY_PROPS, wait_seconds=WAIT), ["host", "model"], tier="operate", title="Deploy a model")
def deploy_model(a, ctx):
    s = state(True)
    hid, m, body = deploy_body(s, a)
    pv = preview(s, hid, m, body)
    if pv["blocking"]:
        raise ToolError("cannot deploy %s on %s: %s" % (m["name"], hid, "; ".join(pv["blocking"])))
    r = api("/api/deploy", dict(body, start=True))
    out = {"engine_id": r["id"], "host": hid, "model": m["name"], "runtime": body["runtime"], "port": body["port"],
           "before_start": pv["notes"] or None}
    out["job"] = wait_task(ctx, r["task"], wait_secs(a))
    if out["job"].get("status") == "done":
        time.sleep(1.5)
        d = next((d for d in host_of(state(True), hid, "slow").get("deps") or [] if d["spec"]["id"] == r["id"]), None)
        if d:
            out["engine"] = dep_rec(state(), hid, d)
        out["balancer_url"] = state()["gw"].get("url") if state()["gw"].get("enabled") else None
    return clean(out)


@tool("engine_action", """Start, stop or restart a console-managed engine, turn start-at-boot on or off (enable / disable), or remove it.
      remove stops the engine and deletes its service and log; the model weights stay on disk.""",
      {"engine_id": {"type": "string", "description": "Engine id or name from list_engines."}, "host": HOST,
       "action": {"type": "string", "enum": ["start", "stop", "restart", "enable", "disable", "remove"]}},
      ["engine_id", "action"], tier="operate", title="Engine action", destructive=True)
def engine_action(a, ctx):
    s = state(True)
    hid, d = find_engine(s, a.get("engine_id"), resolve_host(s, a["host"]) if a.get("host") else None)
    act = a.get("action")
    if act not in ("start", "stop", "restart", "enable", "disable", "remove"):
        raise ToolError("action must be start, stop, restart, enable, disable or remove")
    did = d["spec"]["id"]
    api("/api/deployment", {"host": hid, "id": did, "action": act}, timeout=120)
    out = {"engine_id": did, "name": d["spec"]["name"], "host": hid, "action": act, "accepted": True}
    if act == "remove":
        out["note"] = "service and log removed; weights left at %s" % d["spec"]["model"].get("path")
        return out
    want = {"start": ("online",), "restart": ("online",), "stop": ("stopped", "inactive", "offline", "failed")}.get(act)
    end = time.time() + (25 if want else 15)
    while True:                                     # the node reports a few seconds behind — wait for the change to show
        time.sleep(1.5)
        now = next((x for x in host_of(state(True), hid, "slow").get("deps") or [] if x["spec"]["id"] == did), None)
        st = (now or {}).get("state")
        seen = st in want if want else bool((now or {}).get("enabled")) == (act == "enable")
        if seen or time.time() > end:
            break
    out["state"] = st
    if act in ("enable", "disable"):
        out["starts_at_boot"] = bool((now or {}).get("enabled"))
    elif st == "loading":
        out["note"] = "still loading the model — list_engines shows when it is online"
    return clean(out)


@tool("reconfigure_engine", """Change a console-managed engine's settings: port, bind, GPUs, runtime options, extra arguments,
      environment, start-at-boot. Only what you pass changes. A running engine is restarted with the new settings unless apply=false.""",
      {"engine_id": {"type": "string"}, "host": HOST, "port": DEPLOY_PROPS["port"] | {"description": "New port."},
       "bind": DEPLOY_PROPS["bind"], "gpus": DEPLOY_PROPS["gpus"] | {"description": "GPU indexes to use. [] = CPU only."},
       "options": {"type": "object", "description": "Runtime settings to change, by key — see runtime_options."},
       "name": {"type": "string"}, "extra_args": {"type": "string"}, "env": {"type": "object", "description": "Replaces the environment."},
       "start_at_boot": {"type": "boolean"},
       "apply": {"type": "boolean", "description": "Restart now to apply. Default: yes if it is running, no if it is stopped."},
       "wait_seconds": WAIT}, ["engine_id"], tier="operate", title="Reconfigure an engine", destructive=True)
def reconfigure_engine(a, ctx):
    s = state(True)
    hid, d = find_engine(s, a.get("engine_id"), resolve_host(s, a["host"]) if a.get("host") else None)
    sp = d["spec"]
    spec = {"runtime": sp["runtime"], "name": a.get("name") or sp["name"], "model": sp["model"],
            "port": int(a["port"]) if a.get("port") is not None else sp["port"],
            "bind": bind_addr(a.get("bind"), sp.get("bind") or "0.0.0.0"),
            "gpus": [int(g) for g in a["gpus"]] if a.get("gpus") is not None else sp.get("gpus"),
            "opts": dict(sp.get("opts") or {}, **check_options(s, sp["runtime"], a.get("options"))),
            "extra": a["extra_args"] if a.get("extra_args") is not None else sp.get("extra") or "",
            "env": a["env"] if a.get("env") is not None else sp.get("env") or {},
            "autostart": bool(a["start_at_boot"]) if a.get("start_at_boot") is not None else bool(sp.get("autostart")),
            "restart": sp.get("restart", True)}
    changed = sorted(k for k in ("name", "port", "bind", "gpus", "opts", "extra", "env", "autostart") if spec[k] != sp.get(k))
    if not changed:
        return {"engine_id": sp["id"], "host": hid, "changed": [], "note": "nothing to change — settings already match"}
    body = {"host": hid, "id": sp["id"], "action": "update", "spec": spec}
    if a.get("apply") is not None:
        body["apply"] = bool(a["apply"])
    r = api("/api/deployment", body)
    out = {"engine_id": sp["id"], "host": hid, "changed": changed, "job": wait_task(ctx, r["task"], wait_secs(a))}
    if out["job"].get("status") == "done":
        time.sleep(1.5)
        now = next((x for x in host_of(state(True), hid, "slow").get("deps") or [] if x["spec"]["id"] == sp["id"]), None)
        if now:
            out["engine"] = dep_rec(state(), hid, now)
    return out


@tool("migrate_engine", """Move a console-managed engine to another node, keeping its settings — like dragging the engine card between
      nodes. Weights are copied if the target lacks them. The source keeps running until the target is online (set stop_first
      when both cannot fit at once); if the target fails, the source is left as it was.""",
      {"engine_id": {"type": "string"}, "from_host": dict(HOST, description="Where it runs now. Only needed if the id is ambiguous."),
       "to_host": HOST, "port": {"type": "integer", "description": "Port on the target. Default: same port, or the next free one."},
       "gpus": DEPLOY_PROPS["gpus"] | {"description": "GPU indexes on the target. Default: all."},
       "options": {"type": "object", "description": "Runtime settings to change on the way."},
       "stop_first": {"type": "boolean", "description": "Stop the source before starting the target (default false)."},
       "wait_seconds": WAIT}, ["engine_id", "to_host"], tier="operate", title="Migrate an engine", destructive=True)
def migrate_engine(a, ctx):
    s = state(True)
    src, d = find_engine(s, a.get("engine_id"), resolve_host(s, a["from_host"]) if a.get("from_host") else None)
    dst = resolve_host(s, a.get("to_host"), online=True)
    if src == dst:
        raise ToolError("it already runs on %s" % dst)
    sp = d["spec"]
    used = {int(p) for p in (host_of(s, dst, "slow").get("ports") or {})}
    port = int(a["port"]) if a.get("port") is not None else (free_port(s, dst, sp["port"]) if sp["port"] in used else sp["port"])
    ngpu = [g.get("i") for g in host_of(s, dst, "fast").get("gpus") or []]
    body = {"from": src, "to": dst, "id": sp["id"], "port": port, "stop_first": bool(a.get("stop_first")),
            "gpus": [int(g) for g in a["gpus"]] if a.get("gpus") is not None else ngpu}
    if a.get("options"):
        body["opts"] = dict(sp.get("opts") or {}, **check_options(s, sp["runtime"], a["options"]))
    r = api("/api/migrate", body)
    out = {"engine_id": sp["id"], "from": src, "to": dst, "port": port, "job": wait_task(ctx, r["task"], wait_secs(a))}
    if out["job"].get("status") == "done":
        time.sleep(1.5)
        now = next((x for x in host_of(state(True), dst, "slow").get("deps") or [] if x["spec"]["id"] == sp["id"]), None)
        if now:
            out["engine"] = dep_rec(state(), dst, now)
    return out


@tool("install_runtime", """Install a runtime on a node: llamacpp (build from source), ds4 (clone and build the 0xSufi fork) or
      jev (copy from a node that has it and build its Python environment). Takes minutes. Strata cannot be installed from here.""",
      {"host": HOST, "runtime": {"type": "string", "enum": ["llamacpp", "ds4", "jev"]}, "wait_seconds": WAIT},
      ["host", "runtime"], tier="operate", title="Install a runtime")
def install_runtime(a, ctx):
    s = state()
    hid = resolve_host(s, a.get("host"), online=True)
    if a.get("runtime") not in ("llamacpp", "ds4", "jev"):
        raise ToolError("runtime must be llamacpp, ds4 or jev")
    r = api("/api/runtime", {"host": hid, "runtime": a["runtime"], "action": "install"})
    return {"host": hid, "runtime": a["runtime"], "job": wait_task(ctx, r["task"], wait_secs(a))}


@tool("test_engine", """Send one small request to check that a model answers. With `model`: through the balancer, which also shows
      which node took it. With `engine_id`: straight to that engine. For Jev engines the prompt is the text to classify and the
      answer is the model's decision. A smoke test, not a way to run workloads — for those, call the balancer URL.""",
      {"model": {"type": "string", "description": "A model name the balancer serves (see balancer_status)."},
       "engine_id": {"type": "string", "description": "Or: a console-managed engine to hit directly."},
       "prompt": {"type": "string"}, "max_tokens": {"type": "integer", "description": "Default 64, max 512."}},
      tier="operate", title="Test an engine")
def test_engine(a, ctx):
    s = state()
    mt = min(max(int(a.get("max_tokens") or 64), 1), 512)
    if a.get("engine_id"):
        hid, d = find_engine(s, a["engine_id"])
        sp, o = d["spec"], d["spec"].get("opts") or {}
        jev = sp["runtime"] == "jev"
        name = (d.get("served") or [sp["name"]])[0]
        if jev:
            body = {"model": name, "state": a.get("prompt") or "I was charged twice this month. Get me a human.",
                    "questions": {"answer": {"type": "noul", "instructions": "Is the customer asking for a human?"}}}
        else:
            body = {"model": name, "max_tokens": mt, "stream": False,
                    "messages": [{"role": "user", "content": a.get("prompt") or "Reply with the single word: nominal"}]}
        req = {"host": hid, "port": sp["port"], "body": body, "api_key": o.get("api_key") or (o.get("api_keys") or "").split(",")[0].strip()}
        if jev:
            req["route"] = "systemone"
        t0 = time.time()
        raw = api("/api/chat", req, timeout=300, raw=True)
        ms = round((time.time() - t0) * 1000)
        try:
            j = json.loads(raw)
        except ValueError:
            return {"ok": False, "engine_id": sp["id"], "host": hid, "ms": ms, "error": raw.strip()[-400:] or "no reply from the engine"}
        msg = ((j.get("choices") or [{}])[0].get("message") or {})
        err = j.get("error")
        return clean({"ok": not err and bool(j.get("answers") or msg), "engine_id": sp["id"], "host": hid, "ms": ms,
                      "answer": j.get("answers") if jev else (msg.get("content") or msg.get("reasoning_content")),
                      "usage": j.get("usage"), "error": err.get("message") if isinstance(err, dict) else err}) | {"ok": not err and bool(j.get("answers") or msg)}
    if not a.get("model"):
        raise ToolError("pass model (through the balancer) or engine_id (direct)")
    names = [p["model"] for p in s["gw"].get("pools") or []]
    if a["model"] not in names:
        raise ToolError("the balancer serves no model named %r — it serves: %s" % (a["model"], ", ".join(names) or "nothing right now"))
    r = api("/api/gateway/test", {"model": a["model"], "prompt": a.get("prompt") or "", "max_tokens": mt}, timeout=200)
    return clean({"ok": r.get("ok"), "http_status": r.get("status"), "ms": r.get("ms"), "routed_to": r.get("node"), "engine": r.get("engine"),
                  "answer": r.get("text"), "usage": r.get("usage"), "error": r.get("error")}) | {"ok": bool(r.get("ok"))}


BAL_PROPS = {
    "strategy": {"type": "string", "enum": ["least_busy", "round_robin", "fastest"]},
    "enabled": {"type": "boolean", "description": "Turn the balancer listener on or off."},
    "drain": {"type": "string", "description": "Backend id (host:port) to take out of rotation. Requests in flight finish."},
    "restore": {"type": "string", "description": "Backend id (host:port) to put back in rotation."},
}
BAL_ADMIN = {
    "exposure": {"type": "string", "enum": ["lan", "local"], "description": "Listen on the LAN or on this machine only."},
    "port": {"type": "integer"},
    "key": {"type": "string", "description": "Bearer key clients must send. Empty string removes it."},
}


def configure_balancer(a, ctx):
    s = state()
    ids = {b["id"] for p in s["gw"].get("pools") or [] for b in p.get("backends") or []}
    last = None
    for k, flag in (("drain", True), ("restore", False)):
        if a.get(k):
            if a[k] not in ids:
                raise ToolError("no backend %r — backends: %s" % (a[k], ", ".join(sorted(ids)) or "none"))
            last = api("/api/gateway", {"backend": a[k], "disabled": flag})
    body = {k: a[k] for k in ("strategy", "enabled") if a.get(k) is not None}
    if ACCESS == "admin":
        if a.get("exposure") is not None:
            body["bind"] = a["exposure"]
        body.update({k: a[k] for k in ("port", "key") if a.get(k) is not None})
    elif any(a.get(k) is not None for k in BAL_ADMIN):
        raise ToolError("changing the balancer's exposure, port or key needs admin access (this server runs with %s)" % ACCESS)
    if body:
        last = api("/api/gateway", body)
    if not last:
        raise ToolError("nothing to change — pass strategy, enabled, drain or restore")
    _state["t"] = 0
    return balancer_status({}, ctx)


@tool("run_link_test", """Measure real TCP throughput between nodes (a few seconds of traffic per path) and report Mbit/s,
      retransmits and round-trip time. With no arguments: every path between online nodes.""",
      {"src": HOST, "dst": HOST, "both_directions": {"type": "boolean"},
       "seconds": {"type": "number", "description": "Per path, 1–10 (default 3)."}, "wait_seconds": dict(WAIT, description="Default 90.")},
      tier="operate", title="Run a link test")
def run_link_test(a, ctx):
    s = state()
    body = {"secs": a.get("seconds") or 3}
    if a.get("src") or a.get("dst"):
        if not (a.get("src") and a.get("dst")):
            raise ToolError("pass both src and dst, or neither for every path")
        body.update(src=resolve_host(s, a["src"], online=True), dst=resolve_host(s, a["dst"], online=True), both=bool(a.get("both_directions")))
    t0 = time.time()
    r = api("/api/nettest", body)
    job = wait_task(ctx, r["task"], wait_secs(a, 90), 4)
    res = {k: clean({"mbps": v.get("mbps"), "retransmits": v.get("retrans"), "rtt_ms": round(v["rtt_us"] / 1000.0, 2) if v.get("rtt_us") else None,
                     "link_limit_mbps": v.get("cap"), "ok": v.get("ok"), "error": v.get("err")})
           for k, v in (state(True).get("nettests") or {}).items() if (v.get("ts") or 0) >= t0 - 1}
    return {"job": job, "paths": res}


@tool("run_drive_test", """Read-only speed test of a drive: sequential MB/s, random-read IOPS and latency. It reads from the raw device
      for a few seconds and writes nothing. With no drive: every drive on the node; with no host: every node.""",
      {"host": HOST, "drive": {"type": "string", "description": "Device name such as nvme0n1 or sda (see node_details storage)."},
       "wait_seconds": dict(WAIT, description="Default 90.")}, tier="operate", title="Run a drive test")
def run_drive_test(a, ctx):
    s = state()
    body = {}
    if a.get("host"):
        body["host"] = resolve_host(s, a["host"], online=True)
    if a.get("drive"):
        if not a.get("host"):
            raise ToolError("drive needs host")
        body["dev"] = a["drive"].replace("/dev/", "")
    t0 = time.time()
    r = api("/api/disktest", body)
    secs = wait_secs(a, 90)
    jobs = [wait_task(ctx, t, max(secs - (time.time() - t0), 0), 4) for t in r["tasks"]]
    res = {k: clean({"seq_read_mb_s": v.get("seq"), "random_iops": v.get("iops"), "latency_us": v.get("lat_us"), "p99_latency_us": v.get("p99_us"),
                     "ok": v.get("ok"), "error": v.get("err")})
           for k, v in (state(True).get("disktests") or {}).items() if (v.get("ts") or 0) >= t0 - 1}
    return {"jobs": jobs, "drives": res}


@tool("cancel_task", "Stop a running console task (deploy, install, migration, test). Work already done on the node is not rolled back.",
      {"task_id": {"type": "string"}}, ["task_id"], tier="operate", title="Cancel a task", destructive=True)
def cancel_task(a, ctx):
    api("/api/task/cancel", {"id": a.get("task_id") or ""})
    time.sleep(1)
    return task_rec(api("/api/task?id=" + urllib.parse.quote(a["task_id"])), 6)


@tool("rescan", """Re-read a node's inventory right now (models on disk, runtimes, drives, interfaces) by restarting its collector.
      Use after putting new weights on a node by hand. Telemetry for that node blanks for a few seconds.""",
      {"host": dict(HOST, description=HOST["description"] + " Omit for every node.")}, tier="operate", title="Rescan a node", idempotent=True)
def rescan(a, ctx):
    s = state()
    body = {"host": resolve_host(s, a["host"])} if a.get("host") else {}
    api("/api/rescan", body)
    return {"ok": True, "rescanning": body.get("host") or "all nodes", "note": "inventory is back in about 10 seconds"}


# ═════════════════════════════ admin tools ═════════════════════════════
@tool("container_action", "Start, stop or restart a Docker container on a node.",
      {"host": HOST, "container": {"type": "string"}, "action": {"type": "string", "enum": ["start", "stop", "restart"]}},
      ["host", "container", "action"], tier="admin", title="Container action", destructive=True)
def container_action(a, ctx):
    hid = resolve_host(state(), a.get("host"), online=True)
    api("/api/docker", {"host": hid, "name": a.get("container") or "", "action": a.get("action")}, timeout=120)
    return {"ok": True, "host": hid, "container": a["container"], "action": a["action"]}


@tool("service_action", """Act on a model server the console did not deploy: start / stop / restart its systemd unit, or stop a bare
      process by pid. These belong to the user's own setup — only on an explicit request.""",
      {"host": HOST, "unit": {"type": "string"}, "user_unit": {"type": "boolean", "description": "systemctl --user unit."},
       "pid": {"type": "integer", "description": "Instead of unit: process to stop."},
       "action": {"type": "string", "enum": ["start", "stop", "restart"]}}, ["host", "action"], tier="admin",
      title="External service action", destructive=True)
def service_action(a, ctx):
    hid = resolve_host(state(), a.get("host"), online=True)
    if not a.get("unit") and not a.get("pid"):
        raise ToolError("pass unit or pid")
    api("/api/serving", {"host": hid, "action": a.get("action"), "unit": a.get("unit"), "pid": a.get("pid"),
                         "scope": "user" if a.get("user_unit") else "system"}, timeout=90)
    return {"ok": True, "host": hid, "target": a.get("unit") or "pid %s" % a.get("pid"), "action": a["action"]}


@tool("set_gpu_power_limit", "Cap a GPU's power draw in watts (nvidia-smi -pl). Lasts until the node reboots.",
      {"host": HOST, "gpu": {"type": "integer", "description": "GPU index."}, "watts": {"type": "integer"}},
      ["host", "gpu", "watts"], tier="admin", title="Set GPU power limit", idempotent=True)
def set_gpu_power_limit(a, ctx):
    hid = resolve_host(state(), a.get("host"), online=True)
    r = api("/api/gpu", {"host": hid, "index": int(a.get("gpu", 0)), "power_limit": int(a.get("watts", 0))}, timeout=45)
    return {"ok": True, "host": hid, "gpu": a.get("gpu"), "watts": a.get("watts"), "output": r.get("out")}


@tool("run_command", """Run a shell command on a node as the lab user (who has passwordless sudo) and return its output.
      Anything is possible here, so prefer the specific tools and keep commands read-only unless the user asked for the change.""",
      {"host": HOST, "command": {"type": "string"}, "timeout": {"type": "integer", "description": "Seconds (default 60, max 600)."}},
      ["host", "command"], tier="admin", title="Run a shell command", destructive=True)
def run_command(a, ctx):
    hid = resolve_host(state(), a.get("host"), online=True)
    t = min(max(int(a.get("timeout") or 60), 1), 600)
    r = api("/api/exec", {"host": hid, "cmd": a.get("command") or "", "timeout": t}, timeout=t + 20)
    return clean({"host": hid, "exit_code": r.get("rc"), "stdout": (r.get("out") or "")[-30000:], "stderr": (r.get("err") or "")[-6000:]}) \
        | {"exit_code": r.get("rc")}


@tool("power_action", """Reboot or power off a node, or wake a powered-off one over the network (Wake-on-LAN). reboot / poweroff stop
      every engine on that node; a powered-off node only comes back if Wake-on-LAN works for it. `confirm` must repeat the node id.""",
      {"host": HOST, "action": {"type": "string", "enum": ["reboot", "poweroff", "wake"]},
       "confirm": {"type": "string", "description": "The node id again, for reboot and poweroff."}},
      ["host", "action"], tier="admin", title="Power action", destructive=True)
def power_action(a, ctx):
    s = state()
    hid = resolve_host(s, a.get("host"))
    if a.get("action") == "wake":
        r = api("/api/wake", {"host": hid})
        return {"ok": True, "host": hid, "sent_to": r.get("mac"), "note": "magic packet sent — the node needs up to a minute to appear"}
    if a.get("action") not in ("reboot", "poweroff"):
        raise ToolError("action must be reboot, poweroff or wake")
    if a.get("confirm") != hid:
        raise ToolError("confirm must be exactly %r to %s that node" % (hid, a["action"]))
    if s.get("controller") and hosts_cfg(s)[hid].get("local"):
        note = "this is the machine the console and this MCP server run on — the connection will drop"
    else:
        note = None
    r = api("/api/power", {"host": hid, "action": a["action"], "confirm": hid}, timeout=45)
    return clean({"ok": bool(r.get("ok")), "host": hid, "action": a["action"], "output": r.get("out"), "note": note})


def register_balancer():
    props = dict(BAL_PROPS, **(BAL_ADMIN if ACCESS == "admin" else {}))
    tool("configure_balancer", """Change the load balancer: routing strategy, on / off, or drain / restore one engine behind it
         (drain before maintenance; requests in flight finish). Returns the new balancer status.""",
         props, tier="operate", title="Configure the balancer", idempotent=True)(configure_balancer)


# ───────────────────────────── MCP plumbing ─────────────────────────────
INSTRUCTIONS = """LAB//CONTROL operates a small homelab: four machines (workstation WS-01 — also runs this console, server SRV-02, \
spark SPK-03, workstation3 WS-04) that serve LLMs. A served model is an "engine": a systemd user service on one node, run by one of \
four runtimes (llamacpp, ds4, strata, jev). A balancer on the workstation spreads OpenAI-style requests across engines serving the same model name.

Start with lab_overview. To serve a model: list_models → (preview_deploy) → deploy_model; then test_engine. Long jobs return a \
task_id — follow it with task_status rather than re-issuing the job.

Engines marked managed=false were started outside the console; report them, but do not stop or replace them unless the user asks. \
Do not deploy onto a port that is already listening. Before stopping, removing or moving an engine someone may be using, say what \
you are about to do. Sizes are decimal GB; this server runs with %s access."""


class Ctx:
    def __init__(self, send, token):
        self._send, self._token, self._n = send, token, 0
        self.cancelled = threading.Event()

    def progress(self, message, frac=None):
        if self._token is None:
            return
        self._n += 1
        p = {"progressToken": self._token, "progress": self._n, "message": str(message)[:200]}
        self._send({"jsonrpc": "2.0", "method": "notifications/progress", "params": p})


class Server:
    def __init__(self, rd, wr):
        self.rd, self.wr = rd, wr
        self.lock = threading.Lock()
        self.calls = {}

    def send(self, msg):
        data = (json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        with self.lock:
            try:
                self.wr.write(data)
                self.wr.flush()
            except (BrokenPipeError, ValueError, OSError):
                pass

    def reply(self, mid, result=None, error=None):
        m = {"jsonrpc": "2.0", "id": mid}
        if error:
            m["error"] = error
        else:
            m["result"] = result if result is not None else {}
        self.send(m)

    def serve(self):
        for line in self.rd:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                self.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
                continue
            for m in (msg if isinstance(msg, list) else [msg]):
                if isinstance(m, dict):
                    self.handle(m)

    def handle(self, m):
        method, mid, p = m.get("method"), m.get("id"), m.get("params") or {}
        if not method:
            return                                  # a response to something we sent — we send no requests
        if mid is None:
            if method == "notifications/cancelled":
                c = self.calls.get(p.get("requestId"))
                if c:
                    c.cancelled.set()
            return
        if method == "initialize":
            v = p.get("protocolVersion")
            return self.reply(mid, {"protocolVersion": v if v in PROTOCOLS else PROTOCOLS[1],
                                    "capabilities": {"tools": {"listChanged": False}},
                                    "serverInfo": {"name": "labctl", "title": "LAB//CONTROL", "version": VERSION},
                                    "instructions": INSTRUCTIONS % ACCESS})
        if method == "ping":
            return self.reply(mid, {})
        if method == "tools/list":
            return self.reply(mid, {"tools": [t["spec"] for n, t in TOOLS.items() if allowed(n)]})
        if method == "tools/call":
            name = p.get("name")
            if name not in TOOLS:
                return self.reply(mid, error={"code": -32602, "message": "unknown tool: %s" % name})
            ctx = Ctx(self.send, (p.get("_meta") or {}).get("progressToken"))
            self.calls[mid] = ctx
            threading.Thread(target=self.call, args=(mid, name, p.get("arguments") or {}, ctx), daemon=True).start()
            return
        if method in ("resources/list", "prompts/list", "resources/templates/list"):
            return self.reply(mid, {method.split("/")[0] if "templates" not in method else "resourceTemplates": []})
        self.reply(mid, error={"code": -32601, "message": "method not found: %s" % method})

    def call(self, mid, name, args, ctx):
        try:
            if not allowed(name):
                raise ToolError("%s needs %s access; this server runs with %s. The lab's owner can raise it with --access %s."
                                % (name, TOOLS[name]["tier"], ACCESS, TOOLS[name]["tier"]))
            if not isinstance(args, dict):
                raise ToolError("arguments must be an object")
            sch = TOOLS[name]["spec"]["inputSchema"]
            miss = [k for k in sch["required"] if args.get(k) in (None, "")]
            if miss:
                raise ToolError("missing required argument%s: %s" % ("s" if len(miss) > 1 else "", ", ".join(miss)))
            unknown = [k for k in args if k not in sch["properties"]]
            if unknown:
                raise ToolError("unknown argument%s: %s — %s takes: %s" % ("s" if len(unknown) > 1 else "", ", ".join(unknown), name,
                                                                         ", ".join(sch["properties"]) or "no arguments"))
            res = TOOLS[name]["fn"](args, ctx)
            text = render(res)
            if len(text) > 90000:
                text = text[:90000] + "\n… [reply cut at 90,000 characters — narrow the request]"
            self.reply(mid, {"content": [{"type": "text", "text": text}], "isError": False})
        except ToolError as e:
            self.reply(mid, {"content": [{"type": "text", "text": str(e)}], "isError": True})
        except Exception as e:                                     # a bug here must not take the session down
            self.reply(mid, {"content": [{"type": "text", "text": "labctl-mcp internal error: %s: %s" % (type(e).__name__, e)}], "isError": True})
        finally:
            self.calls.pop(mid, None)


def main():
    global URL, TOKEN, ACCESS
    cfg = {}
    try:
        cfg = json.load(open(os.path.join(HERE, "lab.json")))
    except Exception:
        pass
    bind = cfg.get("bind") or "127.0.0.1"
    ap = argparse.ArgumentParser(description="LAB//CONTROL MCP server (stdio)")
    ap.add_argument("--access", choices=TIERS, default=os.environ.get("LABCTL_MCP_ACCESS") or "operate")
    ap.add_argument("--url", default=os.environ.get("LABCTL_URL")
                    or "http://%s:%d" % ("127.0.0.1" if bind in ("0.0.0.0", "::") else bind, int(cfg.get("port") or 7700)))
    ap.add_argument("--list-tools", action="store_true", help="print the tools this access level exposes and exit")
    a = ap.parse_args()
    if a.access not in TIERS:
        ap.error("access must be one of %s" % ", ".join(TIERS))
    URL, ACCESS = a.url.rstrip("/"), a.access
    TOKEN = os.environ.get("LABCTL_TOKEN") or cfg.get("token") or ""
    register_balancer()
    if a.list_tools:
        for n, t in TOOLS.items():
            if allowed(n):
                print("%-22s %-8s %s" % (n, t["tier"], t["spec"]["description"][:96]))
        return
    Server(sys.stdin.buffer, sys.stdout.buffer).serve()


if __name__ == "__main__":
    main()
