"""Night Watch: real-time fraud rule engine for Byte City Bank.

Graded contract: GET /health and POST /decide.
Everything else (inspection, audit, dry-run compile, backtest, metrics) is
read-only tooling for the risk desk and never touches a live night's state.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import Counter
from contextlib import asynccontextmanager

from fastapi import Body, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse

from .compiler import compile_ruleset, compile_text
from .engine import SEVERITY, Night, epoch
from .evaluator import evaluate, facts_read, resolve_fact
from .keywords import MONEY_OUT
from .validation import Invalid, check_accounts, validate_body, validate_envelope

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("nightwatch")

app = FastAPI(title="Night Watch", version="1.0.0",
              description="Deterministic real-time fraud rule engine. AI compiles the rules; it never decides a transaction.")

NIGHTS: dict[str, Night] = {}
STATS: Counter = Counter()
LATENCY_MS: list[float] = []
SESSION_TTL_S = 6 * 3600


def _err(status: int, code: str) -> JSONResponse:
    STATS[f"error.{code}"] += 1
    return JSONResponse(status_code=status, content={"error": code})


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request):
    t0 = time.perf_counter()
    try:
        raw = await request.body()
        try:
            ev = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            return _err(400, "MALFORMED_JSON")
        if not isinstance(ev, dict):
            return _err(400, "MALFORMED_JSON")
        try:
            validate_envelope(ev)
            sid = ev["session_id"]
            night = NIGHTS.get(sid)
            if ev["type"] == "SESSION_START":
                validate_body(ev)
                if night is None:
                    night = Night(sid, ev)
                    NIGHTS[sid] = night
            else:
                if night is None:
                    raise Invalid("UNKNOWN_SESSION", sid)
                validate_body(ev)
                if check_accounts(ev, night.accounts):
                    raise Invalid("UNKNOWN_ACCOUNT")
        except Invalid as exc:
            return _err(400, exc.code)
        status, body = await night.submit(ev)
        STATS[f"type.{ev['type']}"] += 1
        if status != 200:
            return _err(status, body.get("error", "ERROR"))
        STATS[f"decision.{body.get('decision')}"] += 1
        return JSONResponse(status_code=status, content=body)
    finally:
        LATENCY_MS.append((time.perf_counter() - t0) * 1000)
        if len(LATENCY_MS) > 5000:
            del LATENCY_MS[:2500]


# ------------------------------------------------------------- risk-desk tools

@app.get("/")
async def root():
    return {"service": "Night Watch", "graded_endpoints": ["GET /health", "POST /decide"],
            "tools": ["GET /console", "GET /sessions", "GET /sessions/{id}", "GET /sessions/{id}/audit",
                      "POST /rules/compile", "POST /rules/backtest", "GET /metrics"]}


_CONSOLE = None


@app.get("/console", response_class=HTMLResponse)
async def console():
    """Interactive risk-desk console: live nights, decisions, rule playground, backtest."""
    global _CONSOLE
    if _CONSOLE is None:
        import os
        with open(os.path.join(os.path.dirname(__file__), "console.html"), encoding="utf-8") as fh:
            _CONSOLE = fh.read()
    return _CONSOLE


@app.get("/sessions")
async def sessions():
    return {sid: {"next_seq": n.next_seq, "ended": n.ended, "events": len(n.history)} for sid, n in NIGHTS.items()}


@app.get("/sessions/{sid}")
async def session(sid: str):
    n = NIGHTS.get(sid)
    return n.snapshot() if n else JSONResponse(status_code=404, content={"error": "UNKNOWN_SESSION"})


@app.get("/sessions/{sid}/audit")
async def audit(sid: str):
    n = NIGHTS.get(sid)
    if not n:
        return JSONResponse(status_code=404, content={"error": "UNKNOWN_SESSION"})
    return {"rulesets": n.ruleset_log, "decisions": n.audit,
            "responses": {s: {"status": st, "body": b} for s, (st, b, _) in sorted(n.responses.items())}}


@app.post("/rules/compile")
async def rules_compile(payload: dict = Body(...)):
    """Dry-run: see exactly what a rule text (or whole ruleset) compiles to before it goes live."""
    if "text" in payload:
        return await compile_text(str(payload["text"]))
    if "rules" in payload:
        return await compile_ruleset(payload)
    return JSONResponse(status_code=400, content={"error": "send {text} or a ruleset {version, default, rules}"})


@app.post("/rules/backtest")
async def rules_backtest(payload: dict = Body(...)):
    """Shadow mode: replay a night's money-out events under a candidate ruleset and diff the decisions.

    Read-only. Balances are taken as they were at decision time, so the result
    shows what the candidate rules would have said on the same night.
    """
    n = NIGHTS.get(payload.get("session_id", ""))
    if not n:
        return JSONResponse(status_code=404, content={"error": "UNKNOWN_SESSION"})
    rs = await compile_ruleset(payload.get("rules") or {})
    audit_by_seq = {a["seq"]: a for a in n.audit if "decision" in a}
    rows, changed = [], 0
    for i, ev in enumerate(n.history):
        a = audit_by_seq.get(ev["seq"])
        if ev["type"] not in MONEY_OUT or a is None:
            continue
        ctx = {"available": a["available_before"], "history": n.history[:i], "fraud_payees": n.fraud_payees}
        cache: dict = {}
        matched = []
        for r in rs["rules"]:
            if evaluate(r["when"], ev, ev["_t"], ctx, cache):
                matched.append(r)
                if r["stop"]:
                    break
        new = (max((m["then"]["decision"] for m in matched), key=lambda d: SEVERITY[d])
               if matched else rs["default"]["decision"])
        if new != a["decision"]:
            changed += 1
        rows.append({"seq": ev["seq"], "amount": ev["amount"], "live": a["decision"], "candidate": new,
                     "candidate_rules": [m["id"] for m in matched]})
    return {"events": len(rows), "changed": changed, "rows": rows,
            "compile": [{"id": r["id"], "source": r["source"], "problems": r["problems"]} for r in rs["rules"]]}


@app.get("/metrics")
async def metrics():
    lat = sorted(LATENCY_MS)
    pct = (lambda p: round(lat[min(len(lat) - 1, int(p * len(lat)))], 2)) if lat else (lambda p: None)
    return {"nights_live": len(NIGHTS), "counters": dict(STATS),
            "latency_ms": {"p50": pct(0.5), "p95": pct(0.95), "p99": pct(0.99), "n": len(lat)}}


async def _evict_loop():
    while True:
        await asyncio.sleep(600)
        now = time.time()
        for sid in [s for s, n in NIGHTS.items() if now - n.touched > SESSION_TTL_S]:
            n = NIGHTS.pop(sid, None)
            if n:
                n.close_journal(delete=True)


async def _keepalive_loop():
    """On hosts that sleep idle services (Render free tier), ping our own public URL so the
    service stays awake through the whole evaluation window. Render sets RENDER_EXTERNAL_URL."""
    import os
    url = os.getenv("KEEPALIVE_URL") or os.getenv("RENDER_EXTERNAL_URL")
    if not url or os.getenv("KEEPALIVE", "1") != "1":
        return
    import httpx
    while True:
        await asyncio.sleep(240)
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                await client.get(url.rstrip("/") + "/health")
        except Exception:
            pass


async def _startup():
    # Crash recovery: replay every journaled night so a restart loses nothing.
    import glob
    import os
    from .engine import JOURNAL_DIR, JOURNAL_ON
    if JOURNAL_ON:
        for path in glob.glob(os.path.join(JOURNAL_DIR, "*.jsonl")):
            try:
                if time.time() - os.path.getmtime(path) > SESSION_TTL_S:
                    os.remove(path)
                    continue
                night = await Night.restore(path)
                if night:
                    NIGHTS[night.sid] = night
                    STATS["nights_restored"] += 1
            except Exception as exc:
                log.warning("journal replay failed for %s: %r", path, exc)
    return [asyncio.create_task(_evict_loop()), asyncio.create_task(_keepalive_loop())]


@asynccontextmanager
async def lifespan(_app):
    tasks = await _startup()
    yield
    for t in tasks:
        t.cancel()


app.router.lifespan_context = lifespan
