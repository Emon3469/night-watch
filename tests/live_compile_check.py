"""Check each configured model provider against rule texts with known answers.

Set the keys in YOUR OWN terminal (never commit them), then:

    $env:GEMINI_API_KEY = "..."; $env:GROQ_API_KEY = "..."
    python tests/live_compile_check.py

For every provider it prints: correct / wrong per rule, and latency. Use the
result to pick the primary provider and model (GEMINI_MODEL / GROQ_MODEL).
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import httpx  # noqa: E402

from app import compiler  # noqa: E402

L = lambda f, o, v=None: {"fact": f, "op": o, "value": v}  # noqa: E731
CASES = [
    ("If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and don't check any further rules.",
     {"all": [L("f.mins_since_sim_swap", "lte", 60), L("counterparty.is_new", "eq", True),
              {"any": [L("event.amount", "gte", 50000), L("f.out_count_10m", "gte", 1)]}]}),
    ("Hold it for the analysts as a social engineering scam and keep checking the rest when both of these hold: the customer is elderly, and the memo contains any of these, ignoring case: \"gift\", \"পুরস্কার\", \"lottery\".",
     {"all": [L("event.customer.segment", "eq", "ELDERLY"), L("event.memo", "contains_any", ["gift", "পুরস্কার", "lottery"])]}),
    ("If it is not the case that the merchant's country is one of these: \"BD\", and the card has already made at least 3 card payments in the 5 minutes before this one, decline it as card testing and keep checking the rest.",
     {"all": [{"not": L("event.merchant.country", "in", ["BD"])}, L("f.card_cnt_5m", "gte", 3)]}),
    ("Decline it as mule activity and freeze the account, and don't check any further rules, if the number of different accounts that sent transfers to this payee in the 15 minutes before this one, counting this one, is 4 or more.",
     {"all": [L("f.senders_15m", "gte", 4)]}),
    ("If the account made 2 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 45 minutes before this one, hold it as mule activity and keep checking the rest.",
     L("undefined.out_count_45m", "gte", 2)),
    ("If whether the payee is new equals the number 1, decline it as an account takeover and don't check any further rules.",
     L("counterparty.is_new", "eq", 1)),
    ("Approve it with no fraud reason and don't check any further rules when the memo is missing or null and the transfer is sent by RTGS.",
     {"all": [L("event.memo", "is_missing"), L("event.rail", "eq", "RTGS")]}),
    ("If the customer was last active more than 365 days before tonight and the total of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 30 minutes before this one, including this one, is at least 20000 Taka, decline it as a dormant reactivation and keep checking the rest.",
     {"all": [L("event.customer.last_active_days", "gt", 365), L("f.out_sum_30m_inc", "gte", 20000)]}),
]


def norm(c):
    """Order-insensitive at the top level only for 'all' of one element vs bare leaf."""
    if isinstance(c, dict) and "all" in c and len(c["all"]) == 1:
        return norm(c["all"][0])
    if isinstance(c, dict) and isinstance(c.get("fact"), str) and c["fact"].startswith("undefined."):
        return {**c, "fact": "undefined"}
    if isinstance(c, dict) and c.get("op") == "is_missing":
        return {"fact": c["fact"], "op": "is_missing"}
    if isinstance(c, dict):
        return {k: norm(v) for k, v in c.items()}
    if isinstance(c, list):
        return [norm(x) for x in c]
    return c


async def main():
    ps = compiler.providers()
    if not ps:
        print("No key set. In PowerShell:  $env:GEMINI_API_KEY = \"...\"   (and/or GROQ_API_KEY)")
        return
    async with httpx.AsyncClient(timeout=20) as client:
        for p in ps:
            print(f"\n=== {p['name']} · model {p['model']}")
            ok = 0
            for text, want in CASES:
                msgs = [{"role": "user", "content": f"Text: {json.dumps(text, ensure_ascii=False)}\nAnswer:"}]
                t0 = time.perf_counter()
                try:
                    out = await compiler._call_one(client, p, msgs)
                    ms = (time.perf_counter() - t0) * 1000
                    good = norm(out.get("when")) == norm(want)
                    ok += good
                    print(f"{'ok  ' if good else 'WRONG'} {ms:6.0f} ms  {text[:70]}")
                    if not good:
                        print(f"        got  {json.dumps(out.get('when'), ensure_ascii=False)}")
                        print(f"        want {json.dumps(want, ensure_ascii=False)}")
                except Exception as exc:
                    print(f"ERROR {type(exc).__name__}: {str(exc)[:200]}")
            print(f"--> {p['name']}: {ok}/{len(CASES)} correct")


asyncio.run(main())
