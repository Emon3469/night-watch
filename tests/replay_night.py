"""Replay an official practice night (e.g. Night_Watch_Night_0.json) and diff every graded field.

    python tests/replay_night.py path/to/Night_Watch_Night_0.json [base_url]

Deliveries are sent in the listed order. Consecutive deliveries that share a
wave other than "seq" are sent together (staggered by 20 ms), like the grader's
out-of-order / rush waves. The session_id is suffixed per run so re-runs never
collide with an earlier run's stored answers.

Graded fields: HTTP status, error, decision, reason_codes, matched_rules,
actions, balance_after and every value inside facts. explanation is ignored.
"""
from __future__ import annotations

import asyncio
import json
import sys
import time

import httpx

GRADED = ("error", "decision", "reason_codes", "matched_rules", "actions", "balance_after")


def load(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    return data if isinstance(data, list) else [data]


def diff(exp_status, exp_body, got_status, got_body) -> list[str]:
    out = []
    if exp_status != got_status:
        out.append(f"status {got_status} != {exp_status}")
    exp_body, got_body = exp_body or {}, got_body if isinstance(got_body, dict) else {}
    for k in GRADED:
        if k in exp_body and exp_body.get(k) != got_body.get(k):
            out.append(f"{k}: got {json.dumps(got_body.get(k))} want {json.dumps(exp_body.get(k))}")
    ef, gf = exp_body.get("facts") or {}, got_body.get("facts") or {}
    for k, v in ef.items():
        if gf.get(k) != v or (k not in gf and v is not None):
            out.append(f"facts.{k}: got {json.dumps(gf.get(k, '<absent>'))} want {json.dumps(v)}")
    for k in gf:
        if k not in ef and gf[k] is not None and ef:
            out.append(f"facts.{k}: extra key {json.dumps(gf[k])}")
    return out


async def send(client, base, d, suffix):
    ev = d.get("event")
    if isinstance(ev, dict):
        ev = dict(ev)
        if isinstance(ev.get("session_id"), str):
            ev["session_id"] += suffix
        r = await client.post(f"{base}/decide", json=ev)
    else:  # raw / malformed bodies in the practice file
        raw = d.get("raw") if "raw" in d else ev
        r = await client.post(f"{base}/decide", content=raw if isinstance(raw, (bytes, str)) else json.dumps(raw),
                              headers={"content-type": "application/json"})
    try:
        body = r.json()
    except ValueError:
        body = r.text
    return r.status_code, body


async def run_night(night: dict, base: str) -> tuple[int, int]:
    suffix = f"-r{int(time.time() * 1000) % 10**8}"
    deliveries = night.get("deliveries", [])
    groups, cur = [], []
    for d in deliveries:
        w = d.get("wave", "seq")
        if cur and (w == "seq" or w != cur[0].get("wave")):
            groups.append(cur)
            cur = []
        cur.append(d)
        if w == "seq":
            groups.append(cur)
            cur = []
    if cur:
        groups.append(cur)

    results: dict[int, tuple] = {}
    async with httpx.AsyncClient(timeout=10) as client:
        idx = 0
        for g in groups:
            async def one(i, d, delay):
                await asyncio.sleep(delay)
                t0 = time.perf_counter()
                results[i] = (*await send(client, base, d, suffix), (time.perf_counter() - t0) * 1000)
            await asyncio.gather(*(one(idx + j, d, 0.02 * j) for j, d in enumerate(g)))
            idx += len(g)

    bad = 0
    for i, d in enumerate(deliveries):
        st, body, ms = results[i]
        problems = diff(d.get("status", 200), d.get("body"), st, body)
        ev = d.get("event") if isinstance(d.get("event"), dict) else {}
        tag = f"#{i:<3} seq={ev.get('seq')!s:<4} {str(ev.get('type'))[:15]:<15} wave={d.get('wave')!s:<6} {ms:6.0f}ms"
        if problems:
            bad += 1
            print(f"DIFF {tag}")
            for p in problems:
                print(f"       {p}")
        else:
            print(f"ok   {tag}")
    return len(deliveries), bad


async def main():
    path = sys.argv[1]
    base = sys.argv[2] if len(sys.argv) > 2 else "http://127.0.0.1:8000"
    total = bad = 0
    for night in load(path):
        print(f"== night {night.get('night')} path={night.get('path')} waves={night.get('waves')}")
        n, b = await run_night(night, base)
        total, bad = total + n, bad + b
    print(f"\n{total - bad}/{total} deliveries match")
    sys.exit(1 if bad else 0)


asyncio.run(main())
