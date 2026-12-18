#!/usr/bin/env python3
"""LAB//CONTROL central load balancer.

One OpenAI-compatible endpoint in front of every engine in the lab.  A request names a model; the
balancer picks a healthy engine that serves it, forwards the request, streams the answer back and
keeps per-engine statistics.  It exposes inference routes only: nothing here can control a node.
"""
import collections
import hmac
import http.client
import http.server
import json
import re
import socket
import threading
import time

STRATEGIES = {
    "least_busy": "LEAST BUSY — fewest requests in flight per slot, then lowest latency",
    "round_robin": "ROUND ROBIN — each engine in turn",
    "fastest": "FASTEST — highest measured tokens/s that still has a free slot",
}
MAX_BODY = 64 * 2 ** 20
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
       "transfer-encoding", "upgrade", "content-length", "host", "accept-encoding"}


class BStat:
    """Running statistics for one engine."""

    def __init__(self):
        self.inflight = 0
        self.req = 0
        self.err = 0
        self.fails = 0            # consecutive
        self.eject_until = 0.0
        self.ttfb = None          # EWMA, ms
        self.tps = None           # EWMA, tokens/s
        self.tokens = 0
        self.last = 0.0
        self.last_err = ""


class Gateway:
    def __init__(self, backends_fn, publish, log_event):
        self.backends_fn = backends_fn        # -> list of backend dicts (see labctl.gw_backends)
        self.publish = publish
        self.log_event = log_event
        self.lock = threading.RLock()
        self.cfg = {}
        self.stats = {}                       # backend id -> BStat
        self.rr = collections.Counter()
        self.recent = collections.deque(maxlen=80)
        self.buckets = collections.deque(maxlen=120)     # [second, requests, errors, tokens]
        self.total = {"req": 0, "err": 0, "tokens": 0, "retries": 0, "since": time.time()}
        self.servers = []
        self.listen = []
        self.listen_err = ""
        self._sig = None
        threading.Thread(target=self._pub_loop, daemon=True, name="gw-pub").start()

    # ── configuration / listeners ──
    def configure(self, cfg, lan_addr):
        """cfg: {enabled, bind: lan|local|<ip>, port, strategy, key, disabled:[ids], timeout}"""
        with self.lock:
            old = (self.cfg.get("enabled", True), self.cfg.get("bind"), self.cfg.get("port"), getattr(self, "lan_addr", None))
            self.cfg = dict(cfg or {})
            self.lan_addr = lan_addr
            new = (self.cfg.get("enabled", True), self.cfg.get("bind"), self.cfg.get("port"), lan_addr)
            if old != new or not (self.servers or self.listen_err or not new[0]):
                self._restart()

    def _restart(self):
        for s in self.servers:
            threading.Thread(target=s.shutdown, daemon=True).start()
            try:
                s.server_close()
            except Exception:
                pass
        self.servers, self.listen, self.listen_err = [], [], ""
        if not self.cfg.get("enabled", True):
            return
        bind, port = self.cfg.get("bind", "lan"), int(self.cfg.get("port", 7710))
        addrs = ["127.0.0.1"] if bind == "local" else (["127.0.0.1"] + ([self.lan_addr] if self.lan_addr else []) if bind == "lan" else [bind])
        gw = self

        class H(Handler):
            gateway = gw
        for a in dict.fromkeys(addrs):
            try:
                srv = Server((a, port), H)
            except OSError as e:
                self.listen_err = "%s:%d — %s" % (a, port, e.strerror or e)
                continue
            self.servers.append(srv)
            self.listen.append("%s:%d" % (a, port))
            threading.Thread(target=srv.serve_forever, daemon=True, name="gw-%s" % a).start()

    def url(self):
        bind, port = self.cfg.get("bind", "lan"), int(self.cfg.get("port", 7710))
        host = "127.0.0.1" if bind == "local" else (self.lan_addr or "127.0.0.1") if bind == "lan" else bind
        return "http://%s:%d/v1" % (host, port)

    # ── pools ──
    def stat(self, bid):
        st = self.stats.get(bid)
        if st is None:
            st = self.stats[bid] = BStat()
        return st

    def backends(self):
        """All known engines, annotated with whether the balancer may use each one."""
        dis = set(self.cfg.get("disabled") or [])
        local_only = self.cfg.get("bind", "lan") == "local"
        now, out = time.time(), []
        for b in self.backends_fn():
            b = dict(b)
            st = self.stat(b["id"])
            b["disabled"] = b["id"] in dis
            b["ejected"] = st.eject_until > now
            why = ""
            if b["disabled"]:
                why = "drained by operator"
            elif b["state"] != "up":
                why = b["state"]
            elif b.get("loopback") and not (b.get("local") and local_only):
                why = "engine is bound to loopback — not reachable from the balancer"
            elif b["ejected"]:
                why = "ejected %ds — %s" % (st.eject_until - now, st.last_err or "errors")
            b["why"] = why
            b["usable"] = not why
            out.append(b)
        return out

    def pools(self, bks=None):
        pools = collections.OrderedDict()
        for b in (bks if bks is not None else self.backends()):
            for m in b["models"]:
                pools.setdefault(m, []).append(b)
        return pools

    def resolve(self, model, bks):
        """Model name in a request -> (canonical pool name, backends)."""
        pools = self.pools(bks)
        if model in pools:
            return model, pools[model]
        low = (model or "").lower()
        for name, bs in pools.items():
            if name.lower() == low:
                return name, bs
        by_alias = [b for b in bks if (b.get("name") or "").lower() == low and low]
        if by_alias:
            return by_alias[0]["models"][0] if by_alias[0]["models"] else model, by_alias
        if not model:
            live = [n for n, bs in pools.items() if any(b["usable"] for b in bs)]
            if len(live) == 1:
                return live[0], pools[live[0]]
        return None, []

    def pick(self, pool_name, cands):
        strat = self.cfg.get("strategy", "least_busy")
        if strat not in STRATEGIES:
            strat = "least_busy"
        with self.lock:
            if strat == "round_robin":
                self.rr[pool_name] += 1
                order = sorted(cands, key=lambda b: b["id"])
                return order[self.rr[pool_name] % len(order)]

            def load(b):
                st = self.stat(b["id"])
                return st.inflight / float(max(b.get("slots") or 1, 1))
            if strat == "fastest":
                return min(cands, key=lambda b: (load(b) >= 1, -(self.stat(b["id"]).tps or 0), load(b), self.stat(b["id"]).req))
            return min(cands, key=lambda b: (load(b), self.stat(b["id"]).ttfb or 0, self.stat(b["id"]).req))

    # ── accounting ──
    def _bucket(self):
        sec = int(time.time())
        if not self.buckets or self.buckets[-1][0] != sec:
            self.buckets.append([sec, 0, 0, 0])
        return self.buckets[-1]

    def begin(self, b):
        with self.lock:
            st = self.stat(b["id"])
            st.inflight += 1
            st.last = time.time()

    def end(self, b, ok, ttfb_ms=None, tokens=0, tps=None, err=""):
        with self.lock:
            st = self.stat(b["id"])
            st.inflight = max(0, st.inflight - 1)
            st.req += 1
            if ok:
                st.fails = 0
                if ttfb_ms is not None:
                    st.ttfb = ttfb_ms if st.ttfb is None else st.ttfb * 0.7 + ttfb_ms * 0.3
                if tps:
                    st.tps = tps if st.tps is None else st.tps * 0.7 + tps * 0.3
                st.tokens += tokens
            else:
                st.err += 1
                st.fails += 1
                st.last_err = err[:160]
                if st.fails >= 2:
                    st.eject_until = time.time() + min(15 * 2 ** min(st.fails - 2, 3), 120)
                    self.log_event("warn", b["host"], "BALANCER ejected %s :%d — %s" % (b.get("name") or b["rt"], b["port"], err[:120]))

    def record(self, **r):
        with self.lock:
            r["ts"] = time.time()
            self.recent.append(r)
            bk = self._bucket()
            self.total["req"] += 1
            bk[1] += 1
            if r.get("status", 0) >= 400 or r.get("status", 0) == 0:
                self.total["err"] += 1
                bk[2] += 1
            self.total["tokens"] += r.get("tokens") or 0
            bk[3] += r.get("tokens") or 0

    def snapshot(self):
        with self.lock:
            bks = self.backends()
            now = int(time.time())
            series = {b[0]: b for b in self.buckets}
            last60 = [series.get(now - i, [0, 0, 0, 0]) for i in range(59, -1, -1)]
            pools = []
            for name, bs in self.pools(bks).items():
                pools.append({"model": name, "live": sum(1 for b in bs if b["usable"]), "backends": [self._bjson(b) for b in bs]})
            return {
                "enabled": bool(self.cfg.get("enabled", True)), "bind": self.cfg.get("bind", "lan"),
                "port": int(self.cfg.get("port", 7710)), "listen": list(self.listen), "listen_err": self.listen_err,
                "url": self.url(), "strategy": self.cfg.get("strategy", "least_busy"), "strategies": STRATEGIES,
                "key": bool(self.cfg.get("key")), "total": dict(self.total),
                "inflight": sum(self.stat(b["id"]).inflight for b in bks),
                "rpm": sum(b[1] for b in last60), "epm": sum(b[2] for b in last60), "tpm": sum(b[3] for b in last60),
                "series": [b[1] for b in last60], "pools": pools,
                "engines": len(bks), "live": sum(1 for b in bks if b["usable"]),
                "recent": list(self.recent)[-40:],
            }

    def _bjson(self, b):
        st = self.stat(b["id"])
        return {k: b.get(k) for k in ("id", "host", "port", "rt", "name", "state", "slots", "managed", "usable", "why", "disabled", "ejected", "dep")} | {
            "inflight": st.inflight, "req": st.req, "err": st.err, "ttfb": round(st.ttfb) if st.ttfb is not None else None,
            "tps": round(st.tps, 1) if st.tps else None, "tokens": st.tokens, "last": st.last}

    def _pub_loop(self):
        while True:
            time.sleep(1.5)
            try:
                snap = self.snapshot()
                sig = json.dumps({k: v for k, v in snap.items() if k != "series"}, sort_keys=True, default=str)
                if sig != self._sig or snap["rpm"]:
                    self._sig = sig
                    self.publish("gw", snap)
            except Exception:
                pass


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128


def err_body(msg, typ="invalid_request_error", code=None):
    return json.dumps({"error": {"message": msg, "type": typ, "code": code}}).encode()


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "labctl-balancer"
    gateway = None

    def log_message(self, *a):
        pass

    def reply(self, code, body, ctype="application/json", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def authed(self):
        key = self.gateway.cfg.get("key")
        if not key:
            return True
        got = self.headers.get("Authorization", "")
        got = got[7:] if got.lower().startswith("bearer ") else self.headers.get("x-api-key", "")
        if hmac.compare_digest(got.encode(), str(key).encode()):
            return True
        self.reply(401, err_body("missing or invalid API key", "authentication_error", "invalid_api_key"))
        return False

    def do_GET(self):
        gw = self.gateway
        path = self.path.split("?")[0].rstrip("/")
        try:
            if path in ("", "/health", "/healthz"):
                s = gw.snapshot()
                return self.reply(200, json.dumps({"status": "ok", "service": "labctl-balancer", "models": [p["model"] for p in s["pools"] if p["live"]],
                                                   "engines": s["engines"], "live": s["live"], "inflight": s["inflight"]}).encode())
            if not self.authed():
                return
            if path in ("/v1/models", "/models"):
                data = []
                for name, bs in gw.pools().items():
                    live = [b for b in bs if b["usable"]]
                    if live:
                        data.append({"id": name, "object": "model", "created": int(gw.total["since"]), "owned_by": "labctl",
                                     "engines": [{"node": b["host"], "port": b["port"], "runtime": b["rt"]} for b in live]})
                return self.reply(200, json.dumps({"object": "list", "data": data}).encode())
            self.reply(404, err_body("unknown route %s" % path, code="not_found"))
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        gw = self.gateway
        t0 = time.time()
        path = self.path
        route = path.split("?")[0]
        rec = {"client": self.client_address[0], "path": route, "model": "", "backend": "", "host": "", "status": 0,
               "ms": 0, "ttfb": None, "tokens": 0, "tps": None, "tries": 0, "stream": False, "err": ""}
        try:
            if not self.authed():
                return
            if not re.match(r"^/(v1/)?(chat/completions|completions|embeddings|responses|messages|rerank|reranking|tokenize|detokenize|infill|systemone)$", route):
                rec["status"] = 404
                return self.reply(404, err_body("unknown route %s" % route, code="not_found"))
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                rec["status"] = 413
                return self.reply(413, err_body("request body too large"))
            body = self.rfile.read(n) if n else b""
            try:
                req = json.loads(body or b"{}")
                if not isinstance(req, dict):
                    raise ValueError
            except Exception:
                rec["status"] = 400
                return self.reply(400, err_body("request body must be a JSON object"))
            model = req.get("model") or ""
            rec["model"], rec["stream"] = str(model), bool(req.get("stream"))
            bks = gw.backends()
            pool, members = gw.resolve(model, bks)
            if not members:
                avail = sorted(n for n, bs in gw.pools(bks).items() if any(b["usable"] for b in bs))
                rec["status"], rec["err"] = 404, "model not served"
                return self.reply(404, err_body("model %r is not served by any engine in the lab. Available: %s" % (model, ", ".join(avail) or "none"),
                                                code="model_not_found"))
            rec["model"] = pool
            tried, last = set(), None
            while True:
                cands = [b for b in members if b["usable"] and b["id"] not in tried]
                if not cands:
                    break
                b = gw.pick(pool, cands)
                tried.add(b["id"])
                rec["tries"] += 1
                rec["backend"], rec["host"] = b["id"], b["host"]
                done, last = self.forward(b, route, path, req, body, model, rec, t0)
                if done:
                    return
                with gw.lock:
                    gw.total["retries"] += 1
            if last:
                rec["status"] = last[0]
                return self.reply(last[0], last[1], last[2])
            reasons = "; ".join("%s:%d %s" % (b["host"], b["port"], b["why"]) for b in members if b["why"])
            rec["status"], rec["err"] = 503, "no healthy engine"
            self.reply(503, err_body("no healthy engine for model %r (%s)" % (pool, reasons or "all engines failed"), "server_error", "no_healthy_engine"),
                       extra={"Retry-After": "5"})
        except (BrokenPipeError, ConnectionResetError):
            rec["err"] = rec["err"] or "client disconnected"
            self.close_connection = True
        finally:
            rec["ms"] = round((time.time() - t0) * 1000)
            gw.record(**rec)

    def forward(self, b, route, path, req, body, model, rec, t0):
        """Send the request to one engine.  Returns (finished, (status, body, ctype) of a retryable failure)."""
        gw = self.gateway
        out = body
        if b["models"] and model not in b["models"]:
            real = next((m for m in b["models"] if m.lower() == str(model).lower()), b["models"][0])
            out = json.dumps(dict(req, model=real)).encode()
        hdrs = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        hdrs["Content-Type"] = self.headers.get("Content-Type", "application/json")
        hdrs["Content-Length"] = str(len(out))
        if gw.cfg.get("key"):
            hdrs.pop("Authorization", None)
            hdrs.pop("authorization", None)
        if b.get("api_key"):
            hdrs["Authorization"] = "Bearer " + b["api_key"]
        elif b.get("rt") == "jev" and not any(k.lower() == "authorization" for k in hdrs):
            hdrs["Authorization"] = "Bearer labctl"          # Jev requires a bearer even when it accepts any key
        upath = path if route.startswith("/v1/") else "/v1" + path
        gw.begin(b)
        conn, sent, ttfb, tokens, tps = None, False, None, 0, None
        try:
            try:
                conn = http.client.HTTPConnection(b["addr"], b["port"], timeout=4)
                conn.connect()
                conn.sock.settimeout(float(gw.cfg.get("timeout", 1800)))
                conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                conn.request("POST", upath, body=out, headers=hdrs)
                resp = conn.getresponse()
            except Exception as e:
                msg = "%s: %s" % (type(e).__name__, e)
                gw.end(b, False, err="unreachable — " + msg)
                rec["err"] = msg
                return False, (502, err_body("engine %s:%d unreachable — %s" % (b["host"], b["port"], msg), "server_error", "bad_gateway"), "application/json")
            if resp.status >= 500:
                data = resp.read(65536)
                gw.end(b, False, err="HTTP %d %s" % (resp.status, data[:120].decode("utf-8", "replace")))
                rec["err"] = "HTTP %d from engine" % resp.status
                return False, (resp.status, data, resp.getheader("Content-Type", "application/json"))
            cl = resp.getheader("Content-Length")
            self.send_response(resp.status)
            for k in ("Content-Type", "Cache-Control", "X-Request-Id"):
                if resp.getheader(k):
                    self.send_header(k, resp.getheader(k))
            self.send_header("X-Labctl-Node", b["host"])
            self.send_header("X-Labctl-Engine", "%s:%d" % (b["addr_public"], b["port"]))
            if cl is not None:
                self.send_header("Content-Length", cl)
            else:
                self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            sent = True
            tail, events, t_first = b"", 0, None
            while True:
                chunk = resp.read1(65536)
                if not chunk:
                    break
                if t_first is None:
                    t_first = time.time()
                    ttfb = (t_first - t0) * 1000
                events += chunk.count(b"data: ")
                tail = (tail + chunk)[-24576:]
                if cl is None:
                    self.wfile.write(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
                else:
                    self.wfile.write(chunk)
                self.wfile.flush()
            if cl is None:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            m = re.findall(rb'"(?:completion_tokens|output_tokens)"\s*:\s*(\d+)', tail)
            tokens = int(m[-1]) if m else (max(events - 2, 0) if rec["stream"] else 0)
            m = re.findall(rb'"predicted_per_second"\s*:\s*([\d.]+)', tail)
            gen = time.time() - (t_first if rec["stream"] and t_first else t0)
            tps = float(m[-1]) if m else (tokens / gen if tokens and gen > 0.05 else None)
            ok = resp.status < 400
            gw.end(b, True, ttfb_ms=ttfb, tokens=tokens, tps=tps if ok else None)
            rec.update(status=resp.status, ttfb=round(ttfb) if ttfb else None, tokens=tokens, tps=round(tps, 1) if tps else None)
            return True, None
        except (BrokenPipeError, ConnectionResetError):
            gw.end(b, True)                     # the client went away; not the engine's fault
            rec.update(status=499, err="client disconnected")
            self.close_connection = True
            return True, None
        except Exception as e:
            msg = "%s: %s" % (type(e).__name__, e)
            gw.end(b, False, err=msg)
            rec.update(status=502, err=msg)
            self.close_connection = True
            if sent:
                return True, None               # already streaming: cannot retry elsewhere
            return False, (502, err_body("engine %s:%d failed — %s" % (b["host"], b["port"], msg), "server_error", "bad_gateway"), "application/json")
        finally:
            try:
                if conn:
                    conn.close()
            except Exception:
                pass
