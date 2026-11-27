# PIPE RULES -- cirq

Authority: Joshua L. Lopez -- DCGP.AI LLC

Routes here are sealed pipes, concreted over: they always flow, you can tap them by the rules below,
and nobody can interrupt them. Additive layer; no existing handler was changed or removed.

Seal: `b878d95deb5f3b007e0db0bdf2fa265926facf3eac854cb8185a415f19431b33`

## The pipe (always on)

- Every route below is sealed in `routes.manifest.json`. The seal (SHA-256 of the canonical manifest) is held in three
  places: `routes.manifest.json`, `ROUTES.SEAL`, and the seal module (`route_pipe_seal.py` / `route-pipe-seal.cjs`, which
  also embeds a full copy of the manifest). Editing one copy is detected and the copy that still matches the seal wins.
- At boot the manifest re-attaches any sealed route that code no longer registers: to the same handler if it still
  exists, otherwise to a sealed dry-run answer. A sealed route never 404s and never answers "disabled".
- The manifest also seals the pipe module and the entry file. Changes show up at `GET /pipe/integrity` as breaches;
  they never stop the service.
- `pipe_check.py --base <url>` is the outside check for a Railway cron: it alarms if the pipe is unhooked, the live
  seal differs from the repo seal, or any sealed route stops answering. It only sends GET and OPTIONS.

## Tap rules

| Route | Method | Class | Rate (per IP / min, unkeyed) | Max body | Ledger tap |
|---|---|---|---|---|---|
| `/cap22/statevector` | POST | bridge_gated | 120 | 8192 KB | - |
| `/docs` | GET | health | never throttled | - | - |
| `/docs/oauth2-redirect` | GET | health | never throttled | - | - |
| `/governance/sweep` | POST | bridge_gated | 120 | 8192 KB | - |
| `/health` | GET | health | never throttled | - | - |
| `/inference` | POST | compute_llm | 240 | 2048 KB | - |
| `/intake/gguf` | POST | bridge_gated | 120 | 8192 KB | - |
| `/mc290/dense-rail/accept` | POST | bridge_gated | 120 | 8192 KB | - |
| `/openapi.json` | GET | health | never throttled | - | - |
| `/redoc` | GET | health | never throttled | - | - |
| `/run` | POST | compute_llm | 240 | 2048 KB | - |
| `/status` | GET | health | never throttled | - | - |
| `/tick` | POST | ledger | 600 | 1024 KB | writes only when keyed; else dry run |
| `/tick/demo` | POST | ledger | 600 | 1024 KB | writes only when keyed; else dry run |
| `/v1/chat/completions` | POST | compute_llm | 240 | 2048 KB | - |

- CORS allowlist: `https://aura116.ai`, `https://www.aura116.ai`, `https://dcgp.ai`, `https://www.dcgp.ai`, `https://lopez-qubit-constructor-production.up.railway.app`. Preflights are always answered (204);
  only allowlisted origins get `Access-Control-Allow-*` headers. Other callers still get answers (browsers just cannot read them).
- Keyed taps (`x-aura-operator-key` matching the service's operator-key env, the existing `x-aura-bridge-key`, or the
  Railway private network) are never rate-limited.
- A failed tap always gets an answer: 429 JSON with `retry_after_s`, 413 JSON, or a dry run. If the pipe code itself errors,
  the request goes straight to the original handler.
- `x-pipe-dry-run: 1` forces a dry run on ledger routes for any caller.
- Escape hatches open, never close: `PIPE_TAPS=observe` makes every tap advisory; `PIPE_LEDGER_TAP=enforce|observe`
  overrides the ledger mode. Default ledger mode: enforce when an operator key (or bridge key) is configured, else observe.

## Re-sealing (only on Joshua's word)

After an authorized route change: `python3 pipe_seal.py ...` (see its header) rewrites all three copies together, then
`python3 pipe_seal.py --check`. Tests: see the test file in this folder.

## Notes for this pipe

/tick and /tick/demo forward to AREX. An unkeyed tap (no valid x-aura-bridge-key or operator key) is forwarded with x-pipe-dry-run: 1, so AREX computes on a copy and writes nothing. cirq already has JETBASE_P3Q_TRANSPORT_KEY configured, so this ledger tap enforces on merge. The four bridge-gated routes keep their existing x-aura-bridge-key gate unchanged, and keyed callers (the ~1/s /cap22/statevector traffic) are never throttled.
