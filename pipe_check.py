#!/usr/bin/env python3
# pipe_check.py -- outside-the-concrete route-integrity check. Pure 7-bit ASCII, stdlib.
# Authority: Joshua L. Lopez -- DCGP.AI LLC
#
# Meant for a Railway cron service (HTTP only, no GitHub Actions). It catches the one
# thing a pipe cannot see from inside: the pipe itself being unhooked from the code.
#   python3 pipe_check.py --base https://cirq-production-8232.up.railway.app --seal-file ROUTES.SEAL
# Exit 0 = intact. Exit 1 = breach (prints the reasons). It never sends a write: GETs,
# plus OPTIONS preflights for POST routes.
import argparse
import json
import ssl
import sys
import urllib.error
import urllib.request

CTX = ssl.create_default_context()


def call(method, url, headers=None, timeout=20):
    req = urllib.request.Request(url, method=method, headers=dict({"User-Agent": "pipe-check/1.0"}, **(headers or {})))
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")[:400]
    except Exception as e:
        return 0, str(e)[:200]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--seal-file", default="ROUTES.SEAL")
    ap.add_argument("--integrity-path", default="/pipe/integrity")
    ap.add_argument("--manifest-path", default="/pipe/manifest")
    a = ap.parse_args()
    base = a.base.rstrip("/")
    expected = open(a.seal_file, encoding="ascii").read().strip()
    breaches = []
    st, body = call("GET", base + a.integrity_path)
    integ = {}
    if st != 200:
        breaches.append("pipe_unhooked_or_down:%s" % st)
    else:
        try:
            integ = json.loads(body)
        except Exception:
            breaches.append("integrity_not_json")
    if integ:
        if not integ.get("intact"):
            breaches.extend("live:" + b for b in integ.get("breaches", []))
        if integ.get("seal") != expected:
            breaches.append("live_seal_differs_from_repo_seal")
    st, body = call("GET", base + a.manifest_path)
    routes = []
    if st == 200:
        try:
            routes = json.loads(body).get("manifest", {}).get("routes", [])
        except Exception:
            pass
    answered = {}
    for r in routes:
        p = r.get("path", "")
        if "{" in p or ":" in p:
            continue
        if r.get("method") == "GET":
            code, _ = call("GET", base + p)
        else:
            code, _ = call("OPTIONS", base + p, {"Origin": "https://aura116.ai", "Access-Control-Request-Method": "POST"})
        answered[r["method"] + " " + p] = code
        if code in (0, 404, 405):
            breaches.append("route_not_answering:%s %s:%s" % (r["method"], p, code))
    print(json.dumps({"base": base, "intact": not breaches, "breaches": breaches, "answered": answered}, indent=1))
    return 1 if breaches else 0


if __name__ == "__main__":
    sys.exit(main())
