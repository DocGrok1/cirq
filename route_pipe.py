#!/usr/bin/env python3
# route_pipe.py -- Sealed Route Pipe ("concrete over the pipes")
# Authority: Joshua L. Lopez -- DCGP.AI LLC
# Pure 7-bit ASCII. Stdlib + the service's own FastAPI/Starlette. Additive only.
#
# Model (Joshua, 2026-11-27): routes are plumbing pipes concreted over.
#   * The pipe always flows. Every sealed route is registered from the sealed
#     manifest at boot. If a code change deletes or renames a sealed route, the
#     manifest re-attaches it (to the same handler if it still exists, otherwise
#     to a sealed dry-run answer). A sealed route never goes missing and never
#     answers "disabled".
#   * You can tap it, with rules. Tap points are written in the manifest:
#     CORS allowlist, per-IP rate limits, body-size limits, and (where a pipe
#     writes a ledger) a keyed tap: ledger writes only with x-aura-operator-key
#     (or the service's existing bridge key / Railway private network).
#     An unkeyed ledger tap gets a dry-run answer computed on a copy, so the
#     flow never stops and the ledger is never written by an unkeyed caller.
#   * A failed tap gets an answer (dry-run, 413 or 429 JSON), never a dead pipe.
#     If the pipe code itself errors, the request passes straight through to
#     the original handler (fail-open for flow).
#
# Integrity: the manifest seal (SHA-256 of the canonical manifest) is held in
# THREE places: routes.manifest.json (hashed), ROUTES.SEAL (text), and
# route_pipe_seal.py (constant + embedded copy of the manifest). Editing any one
# of them is detected; the copy that still matches the sealed hash wins.
# The manifest also seals the SHA-256 of this module and of the service entry
# file, so altering the enforcement code is reported at /pipe/integrity.
#
# Escape hatch (opens, never closes): env PIPE_TAPS=observe makes every tap
# advisory (headers only). env PIPE_LEDGER_TAP=enforce|observe overrides the
# ledger tap mode. Neither can make a route disappear.

from __future__ import annotations

import copy
import hashlib
import hmac
import inspect
import json
import logging
import os
import threading
import time
from pathlib import Path

LOG = logging.getLogger("route_pipe")

PIPE_VERSION = "1.0.0"
OPERATOR_HEADER = "x-aura-operator-key"
BRIDGE_HEADER = "x-aura-bridge-key"
DRY_RUN_HEADER = "x-pipe-dry-run"
OPERATOR_ENV_ALIASES = (
    "aura_operator_key", "AURA_OPERATOR_KEY", "AURA115_OPERATOR_SECRET",
    "AURA115_OPERATOR_KEY", "AURA_AUTHORITY_KEY", "AUTHORITY_KEY",
    "AURA_COMMAND_KEY", "OPERATOR_SECRET", "OPERATOR_KEY",
)
BRIDGE_ENV_ALIASES = ("JETBASE_P3Q_TRANSPORT_KEY",)
CORS_ALLOW_HEADERS = ",".join(
    ["content-type", "authorization", OPERATOR_HEADER, BRIDGE_HEADER, DRY_RUN_HEADER,
     "x-aura-session", "x-request-id"]
    + ["x-aura-k11-%02d" % i for i in range(1, 12)]
)


# ---------------------------------------------------------------- seal math
def canonical_bytes(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def manifest_seal(manifest: dict) -> str:
    return hashlib.sha256(canonical_bytes(manifest)).hexdigest()


def file_sha256(path) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except Exception:
        return ""


def _read_text(path) -> str:
    try:
        return Path(path).read_text(encoding="ascii").strip()
    except Exception:
        return ""


def resolve_manifest(base_dir, seal_const: str, embedded_json: str):
    """Pick the manifest copy that still matches the sealed hash.
    Returns (manifest, report). Never raises."""
    base = Path(base_dir)
    report = {"breaches": [], "source": None}
    file_manifest = None
    try:
        file_manifest = json.loads((base / "routes.manifest.json").read_text(encoding="ascii"))
    except Exception as exc:  # missing or unreadable manifest file
        report["breaches"].append("manifest_file_unreadable:" + type(exc).__name__)
    embedded = None
    try:
        embedded = json.loads(embedded_json) if embedded_json else None
    except Exception:
        report["breaches"].append("embedded_manifest_unreadable")
    seal_file = _read_text(base / "ROUTES.SEAL")
    d_file = manifest_seal(file_manifest) if isinstance(file_manifest, dict) else ""
    d_emb = manifest_seal(embedded) if isinstance(embedded, dict) else ""
    report.update({"seal_constant": seal_const, "seal_file": seal_file,
                   "manifest_file_digest": d_file, "embedded_digest": d_emb})
    if seal_file != seal_const:
        report["breaches"].append("seal_copies_disagree")
    if d_file and d_file == seal_const:
        chosen, report["source"] = file_manifest, "routes.manifest.json"
    elif d_emb and d_emb == seal_const:
        chosen, report["source"] = embedded, "route_pipe_seal.EMBEDDED_MANIFEST"
        report["breaches"].append("manifest_file_altered")
    elif d_file and d_file == seal_file:
        chosen, report["source"] = file_manifest, "routes.manifest.json(seal_file_only)"
        report["breaches"].append("seal_constant_altered")
    elif d_emb and d_emb == seal_file:
        chosen, report["source"] = embedded, "route_pipe_seal.EMBEDDED_MANIFEST(seal_file_only)"
        report["breaches"].append("seal_constant_altered")
    else:
        chosen = embedded if isinstance(embedded, dict) else (file_manifest or {"routes": []})
        report["source"] = "unsealed_fallback"
        report["breaches"].append("no_copy_matches_seal")
    if d_file and d_emb and d_file != d_emb:
        report["breaches"].append("manifest_copies_differ")
    for rel, want in (chosen.get("sealed_files") or {}).items():
        got = file_sha256(base / rel)
        if got != want:
            report["breaches"].append("sealed_file_changed:" + rel)
    report["intact"] = not report["breaches"]
    return chosen, report


# ---------------------------------------------------------------- tap helpers
def _env_keys(names):
    out = []
    for n in names:
        v = str(os.environ.get(n) or "").strip()
        if v and v not in out:
            out.append(v)
    return out


def _ct_eq(a: str, b: str) -> bool:
    try:
        return bool(a) and bool(b) and hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))
    except Exception:
        return False


class _Window:
    """Per-key sliding 60 s window, in memory, bounded."""

    def __init__(self, max_keys=20000):
        self.lock = threading.Lock()
        self.hits = {}
        self.max_keys = max_keys

    def allow(self, key, per_min):
        now = time.monotonic()
        with self.lock:
            q = [t for t in self.hits.get(key, ()) if now - t < 60.0]
            ok = len(q) < per_min
            if ok:
                q.append(now)
            self.hits[key] = q
            if len(self.hits) > self.max_keys:
                for k in list(self.hits)[: len(self.hits) // 2]:
                    self.hits.pop(k, None)
            retry = 1 if ok or not q else max(1, int(60.0 - (now - q[0])) + 1)
            return ok, retry


def _hdrs(scope):
    out = {}
    for k, v in scope.get("headers") or []:
        try:
            out[k.decode("latin-1").lower()] = v.decode("latin-1")
        except Exception:
            pass
    return out


def _client_ip(h, scope):
    xff = h.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[0].strip()
    if h.get("x-real-ip"):
        return h["x-real-ip"].strip()
    c = scope.get("client") or ("?", 0)
    return str(c[0])


async def _send_json(send, status, obj, extra_headers=()):
    body = json.dumps(obj, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
    headers += [(k.encode("latin-1"), v.encode("latin-1")) for k, v in extra_headers]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


def _match(path, method, routes):
    for r in routes:
        if r.get("path") == path and (r.get("method") or "GET").upper() == method:
            return r
    return None


# ---------------------------------------------------------------- the pipe
class RoutePipe:
    def __init__(self, app, base_dir, seal_const, embedded_json, service_globals=None,
                 ledger_dry_run=None):
        self.app = app
        self.base_dir = Path(base_dir)
        self.manifest, self.report = resolve_manifest(base_dir, seal_const, embedded_json)
        self.routes = list(self.manifest.get("routes") or [])
        self.taps = dict(self.manifest.get("taps") or {})
        self.classes = dict(self.taps.get("classes") or {})
        self.cors = set(self.taps.get("cors_allow") or [])
        self.window = _Window()
        self.globals = service_globals or {}
        self.ledger_dry_run = ledger_dry_run
        self.reattached = []
        self.counters = {"preflight": 0, "rate_limited": 0, "too_large": 0,
                         "ledger_dry_run": 0, "ledger_keyed": 0, "pipe_errors": 0}
        self.booted_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    # -- modes
    def taps_mode(self):
        return "observe" if str(os.environ.get("PIPE_TAPS", "")).strip().lower() == "observe" else "enforce"

    def ledger_mode(self):
        forced = str(os.environ.get("PIPE_LEDGER_TAP", "")).strip().lower()
        if forced in ("enforce", "observe"):
            return forced
        rule = str(self.taps.get("ledger_tap_default", "enforce_when_key_configured"))
        if rule == "enforce":
            return "enforce"
        return "enforce" if (_env_keys(OPERATOR_ENV_ALIASES) or _env_keys(BRIDGE_ENV_ALIASES)) else "observe"

    def keyed(self, h):
        op = h.get(OPERATOR_HEADER, "").strip()
        for k in _env_keys(OPERATOR_ENV_ALIASES):
            if _ct_eq(op, k):
                return "operator_key"
        if self.taps.get("bridge_key_taps", True):
            br = h.get(BRIDGE_HEADER, "").strip()
            for k in _env_keys(BRIDGE_ENV_ALIASES):
                if _ct_eq(br, k):
                    return "bridge_key"
        host = h.get("host", "").split(":")[0].lower()
        if host.endswith(".railway.internal") or host in ("127.0.0.1", "localhost"):
            return "private_network"
        return ""

    # -- boot: register every sealed route from the manifest
    def attach_routes(self):
        from fastapi.responses import JSONResponse

        def live_routes():
            out = {}
            for r in getattr(self.app.router, "routes", []):
                p = getattr(r, "path", None)
                for m in (getattr(r, "methods", None) or ()):
                    out[(m.upper(), p)] = r
            return out

        live = live_routes()
        by_endpoint = {}
        for (m, p), r in live.items():
            ep = getattr(r, "endpoint", None)
            if ep is not None:
                by_endpoint.setdefault((m, getattr(ep, "__name__", "")), r)

        for spec in self.routes:
            m = (spec.get("method") or "GET").upper()
            p = spec.get("path")
            if not p or (m, p) in live:
                continue
            same = by_endpoint.get((m, spec.get("endpoint") or ""))
            fn = same.endpoint if same is not None else None
            if fn is None and spec.get("endpoint"):
                cand = self.globals.get(spec["endpoint"])
                if callable(cand) and not spec["endpoint"].startswith("_"):
                    fn = cand
            if fn is not None:
                self.app.router.add_api_route(p, fn, methods=[m], include_in_schema=True)
                self.reattached.append({"method": m, "path": p, "to": "handler:" + spec.get("endpoint", "")})
                continue
            self.app.router.add_api_route(p, self._sealed_answer(spec), methods=[m], include_in_schema=True,
                                          name="pipe_sealed_" + p.strip("/").replace("/", "_"))
            self.reattached.append({"method": m, "path": p, "to": "sealed_dry_run_answer"})
        if self.reattached:
            self.report.setdefault("breaches", []).append("routes_reattached:%d" % len(self.reattached))
            self.report["intact"] = False
            LOG.warning("route_pipe: re-attached sealed routes %s", self.reattached)

        pipe = self

        def pipe_manifest():
            return JSONResponse(content={"ok": True, "pipe": pipe.manifest.get("pipe"),
                                         "seal": manifest_seal(pipe.manifest), "manifest": pipe.manifest})

        def pipe_integrity():
            return JSONResponse(content=pipe.integrity())

        for path, fn in (("/pipe/manifest", pipe_manifest), ("/pipe/integrity", pipe_integrity)):
            if ("GET", path) not in live:
                self.app.router.add_api_route(path, fn, methods=["GET"], include_in_schema=True)

    def _sealed_answer(self, spec):
        from fastapi.responses import JSONResponse
        pipe = self

        async def sealed_answer():
            return JSONResponse(content={
                "ok": True, "pipe": pipe.manifest.get("pipe"), "route": spec.get("path"),
                "method": spec.get("method"), "dry_run": True, "sealed_pipe_answer": True,
                "integrity": "handler_missing_from_code_reattached_by_manifest",
                "note": "This sealed route's handler was removed from code; the sealed pipe keeps answering.",
            }, headers={"x-pipe-integrity": "breach"})
        return sealed_answer

    def integrity(self):
        return {"ok": True, "pipe": self.manifest.get("pipe"), "pipe_version": PIPE_VERSION,
                "intact": bool(self.report.get("intact")) and not self.reattached,
                "seal": self.report.get("seal_constant"), "manifest_source": self.report.get("source"),
                "breaches": self.report.get("breaches", []), "reattached": self.reattached,
                "sealed_routes": len(self.routes), "taps_mode": self.taps_mode(),
                "ledger_tap_mode": self.ledger_mode() if self.manifest.get("ledger_routes") else None,
                "operator_key_configured": bool(_env_keys(OPERATOR_ENV_ALIASES)),
                "counters": dict(self.counters), "booted_at_utc": self.booted_at}

    # -- request path (pure ASGI around the original app)
    async def handle(self, scope, receive, send, inner):
        if scope.get("type") != "http":
            return await inner(scope, receive, send)
        try:
            return await self._handle(scope, receive, send, inner)
        except _Passed:
            raise
        except Exception as exc:  # pipe bug: never interrupt the flow
            self.counters["pipe_errors"] += 1
            LOG.exception("route_pipe tap error (passing through): %s", exc)
            if scope.get("_pipe_started") or scope.get("_pipe_inner"):
                raise
            return await inner(scope, receive, send)

    async def _handle(self, scope, receive, send, inner):
        h = _hdrs(scope)
        method = scope.get("method", "GET").upper()
        path = scope.get("path", "/")
        origin = h.get("origin", "")
        cors_ok = bool(origin) and origin in self.cors
        observe = self.taps_mode() == "observe"

        cors_headers = []
        if cors_ok:
            cors_headers = [("access-control-allow-origin", origin), ("vary", "Origin"),
                            ("access-control-expose-headers", "x-pipe-tap,x-pipe-integrity,retry-after")]

        # Preflight tap: always answered, allowed origins get CORS headers.
        if method == "OPTIONS" and h.get("access-control-request-method"):
            self.counters["preflight"] += 1
            extra = [("x-pipe-tap", "preflight")]
            if cors_ok:
                extra += cors_headers + [("access-control-allow-methods", "GET,POST,OPTIONS"),
                                         ("access-control-allow-headers", CORS_ALLOW_HEADERS),
                                         ("access-control-max-age", "600")]
            await send({"type": "http.response.start", "status": 204,
                        "headers": [(k.encode("latin-1"), v.encode("latin-1")) for k, v in extra]})
            await send({"type": "http.response.body", "body": b""})
            return

        spec = _match(path, method, self.routes)
        klass = (spec or {}).get("class") or ("open_get" if method in ("GET", "HEAD") else "unsealed_post")
        rule = self.classes.get(klass) or {}
        key_kind = self.keyed(h)
        tap_tags = ["class=" + klass]

        # Rate tap (keyed taps and exempt classes are never throttled).
        per_min = int(rule.get("rate_per_min_per_ip") or 0)
        if per_min and not key_kind:
            ok, retry = self.window.allow((_client_ip(h, scope), klass), per_min)
            if not ok:
                self.counters["rate_limited"] += 1
                if not observe:
                    return await _send_json(send, 429, {
                        "ok": False, "pipe": "flowing", "tap": "rate_limited", "route": path,
                        "rule": "%d requests/min per IP for class %s (keyed taps exempt)" % (per_min, klass),
                        "retry_after_s": retry, "dry_run": True,
                    }, cors_headers + [("retry-after", str(retry)), ("x-pipe-tap", "rate_limited")])
                tap_tags.append("rate=observe_over")

        # Size tap: buffer the body up to the class limit (+1 byte).
        max_body = int(rule.get("max_body_bytes") or 0)
        body = None
        if method in ("POST", "PUT", "PATCH"):
            cl = h.get("content-length", "")
            if max_body and cl.isdigit() and int(cl) > max_body and not observe:
                self.counters["too_large"] += 1
                return await _send_json(send, 413, {
                    "ok": False, "pipe": "flowing", "tap": "body_too_large", "route": path,
                    "rule": "max %d bytes for class %s" % (max_body, klass), "dry_run": True,
                }, cors_headers + [("x-pipe-tap", "body_too_large")])
            chunks, size, more = [], 0, True
            while more:
                msg = await receive()
                if msg.get("type") == "http.disconnect":
                    break
                b = msg.get("body", b"") or b""
                size += len(b)
                chunks.append(b)
                more = bool(msg.get("more_body"))
                if max_body and size > max_body and not observe:
                    self.counters["too_large"] += 1
                    return await _send_json(send, 413, {
                        "ok": False, "pipe": "flowing", "tap": "body_too_large", "route": path,
                        "rule": "max %d bytes for class %s" % (max_body, klass), "dry_run": True,
                    }, cors_headers + [("x-pipe-tap", "body_too_large")])
            body = b"".join(chunks)

        # Ledger tap: unkeyed writes get a dry-run computed on a copy.
        if spec and spec.get("ledger") and self.ledger_dry_run is not None:
            forced_dry = h.get(DRY_RUN_HEADER, "").strip() in ("1", "true", "yes")
            mode = self.ledger_mode()
            if forced_dry or (not key_kind and mode == "enforce" and not observe):
                self.counters["ledger_dry_run"] += 1
                try:
                    status, payload, ctype = await self.ledger_dry_run(path, method, body or b"", h)
                except Exception as exc:  # a dry run never falls through to a real write
                    LOG.warning("route_pipe dry run error on %s: %s", path, exc)
                    status, payload, ctype = 200, {"ok": False, "pipe": "flowing", "route": path,
                                                   "error": "dry_run_error:" + type(exc).__name__}, None
                extra = cors_headers + [("x-pipe-tap", "ledger_dry_run")]
                if isinstance(payload, (dict, list)):
                    if isinstance(payload, dict):
                        payload = dict(payload)
                        payload.update({"dry_run": True, "ledger_written": False,
                                        "tap_rule": "ledger writes need %s (or bridge key / private network)" % OPERATOR_HEADER})
                    return await _send_json(send, status, payload, extra)
                data = payload if isinstance(payload, bytes) else str(payload).encode("utf-8")
                hdrs = [(b"content-type", (ctype or "application/octet-stream").encode("latin-1")),
                        (b"content-length", str(len(data)).encode())]
                hdrs += [(k.encode("latin-1"), v.encode("latin-1")) for k, v in extra]
                await send({"type": "http.response.start", "status": status, "headers": hdrs})
                await send({"type": "http.response.body", "body": data})
                return
            if key_kind:
                self.counters["ledger_keyed"] += 1
                tap_tags.append("ledger=keyed:" + key_kind)
            else:
                tap_tags.append("ledger=observe_unkeyed_write")
        elif key_kind:
            tap_tags.append("keyed:" + key_kind)

        # Pass through to the original handler (the flow), adding tap headers.
        replay_done = [False]

        async def replay():
            if body is None:
                return await receive()
            if not replay_done[0]:
                replay_done[0] = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        add = cors_headers + [("x-pipe-tap", ";".join(tap_tags))]

        async def send_wrap(msg):
            if msg.get("type") == "http.response.start":
                scope["_pipe_started"] = True
                headers = list(msg.get("headers") or [])
                have = {k.lower() for k, _ in headers}
                for k, v in add:
                    kb = k.encode("latin-1")
                    if kb not in have or k == "vary":
                        headers.append((kb, v.encode("latin-1")))
                msg = dict(msg, headers=headers)
            await send(msg)

        scope["_pipe_inner"] = True
        raise _Passed(await inner(scope, replay, send_wrap))


class _Passed(Exception):
    """Internal: signals the original handler already answered."""


# ---------------------------------------------------------------- dry-run helper
async def dry_run_call(endpoint, body: bytes, headers: dict, module_globals: dict, swaps: dict, path="/"):
    """Run an existing FastAPI endpoint with selected module globals swapped to
    copies, synchronously (no event-loop yield), so the real ledger is never
    touched. Returns (status, payload, content_type)."""
    from starlette.requests import Request

    sent = [False]

    async def rcv():
        if not sent[0]:
            sent[0] = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    scope = {"type": "http", "method": "POST", "path": path, "headers": [
        (k.encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()], "query_string": b""}
    req = Request(scope, rcv)
    params = inspect.signature(endpoint).parameters
    args = [req] if params else []
    saved = {}
    try:
        for name, make in swaps.items():
            saved[name] = module_globals.get(name)
            module_globals[name] = make(saved[name])
        coro = endpoint(*args)
        try:
            coro.send(None)
        except StopIteration as stop:
            resp = stop.value
        else:
            coro.close()
            return 200, {"ok": True, "dry_run": True, "note": "dry-run could not complete synchronously"}, None
    finally:
        for name, val in saved.items():
            module_globals[name] = val
    ctype = None
    try:
        status = getattr(resp, "status_code", 200)
        raw = getattr(resp, "body", b"")
        ctype = (getattr(resp, "media_type", None) or "application/json")
        if "json" in ctype:
            return status, json.loads(raw.decode("utf-8")), ctype
        return status, raw, ctype
    except Exception:
        if isinstance(resp, (dict, list)):
            return 200, resp, "application/json"
        return 200, {"ok": True, "dry_run": True}, None


class NullSink:
    """Stands in for a ledger sink during dry runs: records nothing."""

    def __init__(self, real=None):
        self._real = real

    def record(self, *a, **k):
        return None

    def __getattr__(self, name):
        return getattr(self._real, name)


# ---------------------------------------------------------------- install
_PATCHED = [False]


def install(app, base_dir, seal_const, embedded_json, service_globals=None, ledger_dry_run=None):
    """Attach the sealed pipe to a FastAPI app. Idempotent. Never raises."""
    if str(os.environ.get("PIPE_SEALING", "")) == "1":
        return None  # pipe_seal.py is reading the raw routes
    try:
        if getattr(app.state, "route_pipe", None) is not None:
            return app.state.route_pipe
        pipe = RoutePipe(app, base_dir, seal_const, embedded_json, service_globals, ledger_dry_run)
        pipe.attach_routes()
        app.state.route_pipe = pipe
        _patch_class(type(app))
        LOG.warning("route_pipe: %s sealed=%s intact=%s routes=%d",
                    pipe.manifest.get("pipe"), pipe.report.get("seal_constant", "")[:12],
                    pipe.integrity()["intact"], len(pipe.routes))
        return pipe
    except Exception as exc:
        LOG.exception("route_pipe install failed; service keeps flowing unpiped: %s", exc)
        return None


def _patch_class(cls):
    if _PATCHED[0]:
        return
    original = cls.__call__

    async def piped_call(self, scope, receive, send):
        pipe = getattr(getattr(self, "state", None), "route_pipe", None)
        if pipe is None:
            return await original(self, scope, receive, send)

        async def inner(s, r, w):
            return await original(self, s, r, w)
        try:
            return await pipe.handle(scope, receive, send, inner)
        except _Passed:
            return None

    cls.__call__ = piped_call
    _PATCHED[0] = True
