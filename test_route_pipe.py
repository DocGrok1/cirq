#!/usr/bin/env python3
# test_route_pipe.py -- proves the sealed pipe: every sealed route answers,
# deleted/renamed routes are re-attached, tampered manifests lose, taps answer.
# Run: python3 test_route_pipe.py      (stdlib unittest + fastapi TestClient)
# Pure 7-bit ASCII. No network: backends are unset, so proxy routes answer
# with their own "backend unavailable" replies, which still count as answers.
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENTRY = os.environ.get("PIPE_TEST_ENTRY", "main.py")
MODULE = ENTRY[:-3]

PROBE = r'''
import json, os, sys
sys.path.insert(0, os.getcwd())
from fastapi.testclient import TestClient
import %(module)s as svc
c = TestClient(svc.app, raise_server_exceptions=False)
man = json.load(open(os.environ.get("PIPE_PROBE_MANIFEST") or "routes.manifest.json"))
out = {"routes": {}}
for r in man["routes"]:
    m, p = r["method"], r["path"]
    if "{" in p:
        continue
    resp = c.request(m, p, json={} if m == "POST" else None)
    out["routes"][m + " " + p] = resp.status_code
try:
    out["integrity"] = c.get("/pipe/integrity").json()
except Exception as exc:
    out["integrity"] = {"error": str(exc)}
print("PIPE_JSON" + json.dumps(out))
'''


def run_probe(workdir, env_extra=None, unpiped=False):
    env = dict(os.environ)
    env.pop("PIPE_TAPS", None)
    for name in ("aura_operator_key", "AURA_OPERATOR_KEY", "AURA115_OPERATOR_SECRET", "AURA115_OPERATOR_KEY",
                 "AURA_AUTHORITY_KEY", "AUTHORITY_KEY", "AURA_COMMAND_KEY", "OPERATOR_SECRET", "OPERATOR_KEY",
                 "JETBASE_P3Q_TRANSPORT_KEY", "PIPE_LEDGER_TAP"):
        env.pop(name, None)   # no keys configured: same answers as before the pipe
    env["PIPE_PROBE_MANIFEST"] = str(HERE / "routes.manifest.json")
    if unpiped:
        env["PIPE_SEALING"] = "1"   # install() is skipped: raw, unpiped baseline
    env.update(env_extra or {})
    p = subprocess.run([sys.executable, "-c", PROBE % {"module": MODULE}], cwd=str(workdir),
                       env=env, capture_output=True, text=True, timeout=600)
    for line in p.stdout.splitlines():
        if line.startswith("PIPE_JSON"):
            return json.loads(line[len("PIPE_JSON"):])
    raise AssertionError("probe failed: " + p.stderr[-2000:])


def clone_service():
    tmp = Path(tempfile.mkdtemp(prefix="pipe-test-"))
    for item in HERE.iterdir():
        if item.name in (".git", "node_modules", "__pycache__"):
            continue
        dst = tmp / item.name
        if item.is_dir():
            shutil.copytree(item, dst, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copy2(item, dst)
    return tmp


def pick_route(man):
    for r in man["routes"]:
        if r["method"] == "POST" and "{" not in r["path"] and r.get("endpoint"):
            return r
    return man["routes"][0]


class SealedPipe(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.man = json.load(open(HERE / "routes.manifest.json"))
        cls.base = run_probe(HERE, unpiped=True)
        cls.piped = run_probe(HERE)

    def test_boot_integrity_intact(self):
        integ = self.piped["integrity"]
        self.assertTrue(integ.get("intact"), integ)
        self.assertEqual(integ.get("breaches"), [])

    def test_every_sealed_route_still_answers_same_as_before(self):
        for key, code in self.base["routes"].items():
            self.assertNotIn(self.piped["routes"][key], (404, 405), key)
            self.assertEqual(self.piped["routes"][key], code, key)

    def test_deleted_route_decorator_is_reattached_to_same_handler(self):
        r = pick_route(self.man)
        tmp = clone_service()
        try:
            src = (tmp / ENTRY).read_text()
            pat = re.compile(r'^@(app|router)\.%s\("%s"[^\n]*\n' % (r["method"].lower(), re.escape(r["path"])), re.M)
            new, n = pat.subn("", src, count=1)
            self.assertEqual(n, 1, "could not simulate deletion of %s" % r["path"])
            (tmp / ENTRY).write_text(new)
            out = run_probe(tmp)
            key = r["method"] + " " + r["path"]
            self.assertNotIn(out["routes"][key], (404, 405), out["routes"][key])
            self.assertEqual(out["routes"][key], self.base["routes"][key])
            self.assertFalse(out["integrity"]["intact"])
            self.assertTrue(any(x["path"] == r["path"] for x in out["integrity"]["reattached"]))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_fully_deleted_handler_gets_sealed_answer_not_404(self):
        r = pick_route(self.man)
        tmp = clone_service()
        try:
            src = (tmp / ENTRY).read_text()
            pat = re.compile(r'^@(app|router)\.%s\("%s"[^\n]*\n(async )?def %s\(' % (
                r["method"].lower(), re.escape(r["path"]), re.escape(r["endpoint"])), re.M)
            new, n = pat.subn(lambda mm: (mm.group(2) or "") + "def _agent_deleted_%s(" % r["endpoint"], src, count=1)
            self.assertEqual(n, 1)
            (tmp / ENTRY).write_text(new)
            out = run_probe(tmp)
            key = r["method"] + " " + r["path"]
            self.assertEqual(out["routes"][key], 200)
            self.assertFalse(out["integrity"]["intact"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_tampered_manifest_file_loses_to_sealed_copy(self):
        r = pick_route(self.man)
        tmp = clone_service()
        try:
            m = json.load(open(tmp / "routes.manifest.json"))
            m["routes"] = [x for x in m["routes"] if x["path"] != r["path"]]
            (tmp / "routes.manifest.json").write_text(json.dumps(m))
            src = (tmp / ENTRY).read_text()
            pat = re.compile(r'^@(app|router)\.%s\("%s"[^\n]*\n' % (r["method"].lower(), re.escape(r["path"])), re.M)
            (tmp / ENTRY).write_text(pat.sub("", src, count=1))
            out = run_probe(tmp)
            self.assertNotIn(out["routes"].get(r["method"] + " " + r["path"], 404), (404, 405))
            self.assertIn("manifest_file_altered", out["integrity"]["breaches"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_tampered_pipe_module_is_reported(self):
        tmp = clone_service()
        try:
            with open(tmp / "route_pipe.py", "a") as f:
                f.write("\n# agent edit\n")
            out = run_probe(tmp)
            self.assertIn("sealed_file_changed:route_pipe.py", out["integrity"]["breaches"])
            for key, code in self.base["routes"].items():
                self.assertNotIn(out["routes"][key], (404, 405), key)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class Taps(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for name in ("aura_operator_key", "AURA_OPERATOR_KEY", "AURA115_OPERATOR_SECRET", "AURA115_OPERATOR_KEY",
                     "AURA_AUTHORITY_KEY", "AUTHORITY_KEY", "AURA_COMMAND_KEY", "OPERATOR_SECRET", "OPERATOR_KEY",
                     "JETBASE_P3Q_TRANSPORT_KEY", "PIPE_LEDGER_TAP", "PIPE_TAPS"):
            os.environ.pop(name, None)
        sys.path.insert(0, str(HERE))
        os.environ.pop("PIPE_SEALING", None)
        from fastapi.testclient import TestClient
        cls.svc = __import__(MODULE)
        cls.c = TestClient(cls.svc.app, raise_server_exceptions=False)
        cls.man = json.load(open(HERE / "routes.manifest.json"))
        cls.pipe = cls.svc.app.state.route_pipe

    def test_cors_preflight_allowlisted(self):
        r = pick_route(self.man)
        ok = self.c.options(r["path"], headers={"Origin": "https://aura116.ai", "Access-Control-Request-Method": "POST"})
        self.assertEqual(ok.status_code, 204)
        self.assertEqual(ok.headers.get("access-control-allow-origin"), "https://aura116.ai")
        self.assertIn("x-aura-operator-key", ok.headers.get("access-control-allow-headers", ""))
        bad = self.c.options(r["path"], headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"})
        self.assertEqual(bad.status_code, 204)
        self.assertIsNone(bad.headers.get("access-control-allow-origin"))

    def test_cors_header_on_answers(self):
        g = self.c.get("/pipe/integrity", headers={"Origin": "https://dcgp.ai"})
        self.assertEqual(g.headers.get("access-control-allow-origin"), "https://dcgp.ai")

    def test_body_too_large_gets_answer(self):
        r = pick_route(self.man)
        limit = int((self.pipe.classes.get(r["class"]) or {}).get("max_body_bytes") or 0)
        if not limit:
            self.skipTest("no size tap on this class")
        resp = self.c.post(r["path"], content=b"x" * (limit + 10), headers={"content-type": "application/json"})
        self.assertEqual(resp.status_code, 413)
        self.assertEqual(resp.json()["pipe"], "flowing")

    def test_rate_limit_answers_429_and_keyed_bypass(self):
        self.pipe.classes["test_class"] = {"rate_per_min_per_ip": 3}
        r = pick_route(self.man)
        spec = next(x for x in self.pipe.routes if x["path"] == r["path"] and x["method"] == r["method"])
        old = spec["class"]
        spec["class"] = "test_class"
        try:
            codes = [self.c.post(r["path"], json={}, headers={"x-forwarded-for": "203.0.113.9"}).status_code for _ in range(5)]
            self.assertEqual(codes[-1], 429)
            self.assertNotIn(404, codes)
            os.environ["AURA_OPERATOR_KEY"] = "pipe-test-key"
            k = self.c.post(r["path"], json={}, headers={"x-forwarded-for": "203.0.113.9", "x-aura-operator-key": "pipe-test-key"})
            self.assertNotEqual(k.status_code, 429)
        finally:
            spec["class"] = old
            os.environ.pop("AURA_OPERATOR_KEY", None)

    def test_observe_mode_never_blocks(self):
        os.environ["PIPE_TAPS"] = "observe"
        try:
            r = pick_route(self.man)
            limit = int((self.pipe.classes.get(r["class"]) or {}).get("max_body_bytes") or 1024)
            resp = self.c.post(r["path"], content=b"{" + b" " * (limit + 10) + b"}", headers={"content-type": "application/json"})
            self.assertNotEqual(resp.status_code, 413)
        finally:
            os.environ.pop("PIPE_TAPS", None)

    def test_ledger_taps(self):
        ledger = [x for x in self.pipe.routes if x.get("ledger")]
        if not ledger:
            self.skipTest("no ledger routes on this pipe")
        os.environ["AURA_OPERATOR_KEY"] = "pipe-test-key"
        try:
            rt = getattr(self.svc, "_runtime", None)
            for spec in ledger:
                before = (getattr(rt, "cycle", None), getattr(rt, "previous_receipt_hash", None))
                d = self.c.post(spec["path"], json={})
                after = (getattr(rt, "cycle", None), getattr(rt, "previous_receipt_hash", None))
                self.assertEqual(before, after, "dry run must not touch the ledger: " + spec["path"])
                self.assertNotIn(d.status_code, (404, 405))
                self.assertIn("ledger_dry_run", d.headers.get("x-pipe-tap", ""), spec["path"])
                k = self.c.post(spec["path"], json={}, headers={"x-aura-operator-key": "pipe-test-key"})
                self.assertNotIn("ledger_dry_run", k.headers.get("x-pipe-tap", ""), spec["path"])
                self.assertNotIn(k.status_code, (404, 405))
        finally:
            os.environ.pop("AURA_OPERATOR_KEY", None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
