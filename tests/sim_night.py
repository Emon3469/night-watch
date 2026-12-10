"""End-to-end smoke night against a running service.

    python tests/sim_night.py http://127.0.0.1:8000

Covers: SESSION_START, rule hot-swap, out-of-order wave, duplicates, payload
mismatch, a lost event (gap timeout) and its late STALE copy, a 30-request rush
on one account (no overdraft), holds + analyst verdicts, freeze, validation.
"""
from __future__ import annotations

import asyncio
import sys
import uuid

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
SID = "T-" + uuid.uuid4().hex[:6]
CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 900,
        "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Rajshahi"}
CUST2 = dict(CUST, id="C-2")
R1 = {"id": "R-ATO-02", "priority": 10, "enabled": True,
      "text": "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and don't check any further rules."}
R3 = {"id": "R-ATO-03", "priority": 20, "enabled": True,
      "text": "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."}
DEFAULT = {"decision": "APPROVE", "reason": "NONE"}
fails = 0


def ts(m: int, s: int = 0) -> str:
    h, mm = 22 + m // 60, m % 60
    return f"2026-12-10T{h:02d}:{mm:02d}:{s:02d}+06:00"


def ev(seq, typ, m, **kw):
    e = {"session_id": SID, "seq": seq, "type": typ, "ts": ts(m), "received_at": ts(m, 5)}
    e.update(kw)
    return e


def transfer(seq, m, amount, cp="X-9", first_seen=None, acct="A-1", cust=CUST, rail="NPSB"):
    return ev(seq, "TRANSFER", m, customer=cust, account_id=acct, amount=amount, rail=rail,
              device_id="D-1", geo="Dhaka",
              counterparty={"account_id": cp, "bank": "EBL", "name": "X", "first_seen": first_seen})


def check(name, got, **want):
    global fails
    status, body = got
    for k, v in want.items():
        actual = status if k == "status" else body.get(k)
        if actual != v:
            fails += 1
            print(f"FAIL {name}: {k} = {actual!r}, want {v!r}   body={body}")
            return
    print(f"ok   {name}")


async def post(c, e):
    r = await c.post(f"{BASE}/decide", json=e)
    return r.status_code, r.json()


async def main():
    async with httpx.AsyncClient(timeout=10) as c:
        start = ev(1, "SESSION_START", 0, config={
            "night_start": ts(0), "night_end": ts(110), "hold_capacity_per_hour": 1, "gap_timeout_ms": 1500,
            "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
                         {"account_id": "A-2", "customer_id": "C-2", "balance": 5000}],
            "rules": {"version": "R-1", "default": DEFAULT, "rules": [R1]}})
        check("start", await post(c, start), status=200, decision="ACK")
        check("dup start", await post(c, start), status=200, decision="ACK")
        check("unknown session", await post(c, dict(transfer(2, 1, 10), session_id="nope")), status=400, error="UNKNOWN_SESSION")
        check("bad amount", await post(c, transfer(2, 1, -5)), status=400, error="INVALID_FIELD")
        check("bool amount", await post(c, transfer(2, 1, True)), status=400, error="INVALID_FIELD")
        check("unknown type", await post(c, ev(2, "NOPE", 1)), status=400, error="UNKNOWN_TYPE")
        check("missing field", await post(c, ev(2, "SIM_SWAP", 1)), status=400, error="MISSING_FIELD")
        check("unknown account", await post(c, transfer(2, 1, 10, acct="A-9")), status=400, error="UNKNOWN_ACCOUNT")
        r = await c.post(f"{BASE}/decide", content=b"{not json")
        check("malformed", (r.status_code, r.json()), status=400, error="MALFORMED_JSON")

        # out-of-order wave: 3 arrives before 2
        e2 = ev(2, "SIM_SWAP", 2, customer=CUST)
        e3 = transfer(3, 5, 60000)
        r3, r2 = await asyncio.gather(post(c, e3), post(c, e2))
        check("ooo sim swap", r2, decision="ACK")
        check("ooo ATO decline+freeze", r3, decision="DECLINE", reason_codes=["ACCOUNT_TAKEOVER"],
              matched_rules=["R-ATO-02"], actions=[{"type": "FREEZE", "account_id": "A-1"}], balance_after=100000)
        if r3[1].get("facts") != {"f.mins_since_sim_swap": 3, "counterparty.is_new": True, "f.out_count_10m": 0}:
            print("FAIL facts", r3[1].get("facts")); globals()["fails"] += 1
        check("dup replays", await post(c, e3), decision="DECLINE")
        check("payload mismatch", await post(c, dict(e3, amount=1)), status=409, error="PAYLOAD_MISMATCH")
        check("frozen", await post(c, transfer(4, 6, 10)), decision="DECLINE", reason_codes=["ACCOUNT_FROZEN"])
        check("money in to frozen", await post(c, ev(5, "SALARY_CREDIT", 7, customer=CUST, account_id="A-1",
                                                      amount=1000, source="ACME")),
              decision="APPROVE", balance_after=101000)
        # hot swap rules
        check("rules update", await post(c, ev(6, "RULES_UPDATE", 8, rules={"version": "R-2", "default": DEFAULT,
                                                                            "rules": [R1, R3]})), decision="ACK")
        # C-2: two failed logins + sim swap -> HOLD (capacity 1/h) then capacity exceeded
        await post(c, ev(7, "LOGIN", 9, customer=CUST2, device_id="D-2", geo="Dhaka", success=False))
        await post(c, ev(8, "LOGIN", 10, customer=CUST2, device_id="D-2", geo="Dhaka", success=False))
        await post(c, ev(9, "SIM_SWAP", 11, customer=CUST2))
        check("hold", await post(c, transfer(10, 12, 1000, cp="X-5", first_seen="2026-01-01", acct="A-2", cust=CUST2)),
              decision="HOLD", reason_codes=["ACCOUNT_TAKEOVER"], balance_after=4000)
        check("hold capacity", await post(c, transfer(11, 13, 1000, cp="X-5", first_seen="2026-01-01", acct="A-2", cust=CUST2)),
              decision="APPROVE", reason_codes=["HOLD_CAPACITY_EXCEEDED"], matched_rules=["R-ATO-03"], balance_after=3000)
        check("verdict fraud", await post(c, ev(12, "ANALYST_VERDICT", 14, ref_seq=10, verdict="FRAUD")), decision="ACK")
        st = (await c.get(f"{BASE}/sessions/{SID}")).json()
        if st["accounts"]["A-2"]["available"] != 4000 or "X-5" not in st["confirmed_fraud_payees"]:
            print("FAIL release", st); globals()["fails"] += 1
        else:
            print("ok   hold released + payee confirmed")

        # lost event 13: 14 must wait ~1.5s then proceed; late 13 -> STALE_SEQ
        t0 = asyncio.get_running_loop().time()
        check("after gap", await post(c, ev(14, "SIM_SWAP", 16, customer=CUST)), decision="ACK")
        waited = asyncio.get_running_loop().time() - t0
        print(f"{'ok  ' if 1.3 < waited < 3 else 'FAIL'} gap wait {waited:.2f}s")
        check("late copy", await post(c, ev(13, "SIM_SWAP", 15, customer=CUST)), status=409, error="STALE_SEQ")

        # rush: 30 parallel 200-Taka cash-outs from A-2 (balance 4000) -> exactly 20 approved
        rush = [ev(15 + i, "MFS_CASHOUT", 20, customer=CUST2, account_id="A-2", amount=200, agent_id="AG-1", geo="Dhaka")
                for i in range(30)]
        res = await asyncio.gather(*(post(c, e) for e in reversed(rush)))
        approved = sum(1 for s, b in res if b.get("decision") == "APPROVE")
        print(f"{'ok  ' if approved == 20 else 'FAIL'} rush approved {approved}/30 (want 20)")
        check("end", await post(c, ev(45, "SESSION_END", 30)), decision="ACK")
    print(f"\n{fails} failure(s)")
    sys.exit(1 if fails else 0)


asyncio.run(main())
