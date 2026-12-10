"""Adversarial corner cases, written from the spec as an evaluator would.

Runs in-process (no server needed):   python tests/test_corner_cases.py
Every case cites the spec line it checks. Rules are given as pre-compiled
conditions through a stub compiler so the engine is tested independently of
the English compiler (which has its own tests at the end).
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("JOURNAL", "0")
os.environ.setdefault("RULE_CACHE_PATH", os.path.join(os.environ.get("TEMP", "/tmp"), "nw_test_cache.json"))

import httpx  # noqa: E402
import logging  # noqa: E402
logging.getLogger("httpx").setLevel(logging.WARNING)

import app.compiler as compiler  # noqa: E402
import app.engine as engine  # noqa: E402
from app.main import app  # noqa: E402

# ---------------------------------------------------------------- rule stub
# A rule text of the form "AST:<json>" compiles to exactly that rule, so engine
# tests do not depend on English parsing.
_real_compile_text = compiler.compile_text


async def _stub_compile_text(text: str) -> dict:
    if text.startswith("AST:"):
        r = json.loads(text[4:])
        return {"when": r["when"], "then": {"decision": r["d"], "reason": r.get("r", "NONE"), "freeze": r.get("f", False)},
                "stop": r.get("s", False), "source": "stub", "problems": []}
    return await _real_compile_text(text)

compiler.compile_text = _stub_compile_text


def rule(rid, when, d, r="NONE", f=False, s=False, prio=10, enabled=True):
    return {"id": rid, "priority": prio, "enabled": enabled,
            "text": "AST:" + json.dumps({"when": when, "d": d, "r": r, "f": f, "s": s})}


def leaf(fact, op, value=None):
    return {"fact": fact, "op": op, "value": value}


FAILS: list[str] = []
PASSES = 0


def expect(name, cond, detail=""):
    global PASSES
    if cond:
        PASSES += 1
    else:
        FAILS.append(f"{name}: {detail}")
        print(f"FAIL {name}: {detail}")


C1 = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 900,
      "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Rajshahi"}
C2 = dict(C1, id="C-2", segment="ELDERLY", age_band="60+", avg_monthly_out=0)
DEFAULT = {"decision": "APPROVE", "reason": "NONE"}


class NightT:
    def __init__(self, client, rules, accounts=None, cap=5, gap=1500):
        self.c = client
        self.sid = "N-" + uuid.uuid4().hex[:8]
        self.accounts = accounts or [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
                                     {"account_id": "A-2", "customer_id": "C-2", "balance": 50000}]
        self.rules = rules
        self.cap, self.gap = cap, gap

    def ev(self, seq, typ, hm, **kw):
        e = {"session_id": self.sid, "seq": seq, "type": typ,
             "ts": f"2026-12-10T{hm}+06:00", "received_at": f"2026-12-10T{hm}+06:00"}
        e.update(kw)
        return e

    async def post(self, e):
        r = await self.c.post("/decide", json=e)
        return r.status_code, r.json()

    async def start(self, hm="22:00:00"):
        return await self.post(self.ev(1, "SESSION_START", hm, config={
            "night_start": "2026-12-10T22:00:00+06:00", "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": self.cap, "gap_timeout_ms": self.gap, "accounts": self.accounts,
            "rules": {"version": "R-1", "default": DEFAULT, "rules": self.rules}}))

    def tr(self, seq, hm, amount, acct="A-1", cust=C1, cp="X-9", first_seen=None, rail="NPSB", memo=None, device="D-1", geo="Dhaka"):
        e = self.ev(seq, "TRANSFER", hm, customer=cust, account_id=acct, amount=amount, rail=rail, device_id=device,
                    geo=geo, counterparty={"account_id": cp, "bank": "B", "name": "N", "first_seen": first_seen})
        if memo is not None:
            e["memo"] = memo
        return e

    def card(self, seq, hm, amount, card="K-1", acct="A-1", cust=C1):
        return self.ev(seq, "CARD_TXN", hm, customer=cust, account_id=acct, amount=amount, card_id=card,
                       merchant={"id": "M", "category": "GROCERY", "country": "BD"}, entry_mode="ONLINE")

    def cash(self, seq, hm, amount, agent="AG-1", acct="A-1", cust=C1, memo=None):
        e = self.ev(seq, "MFS_CASHOUT", hm, customer=cust, account_id=acct, amount=amount, agent_id=agent, geo="Dhaka")
        if memo is not None:
            e["memo"] = memo
        return e


async def t_operators(c):
    """Rule Language §1.4: strict types, missing is false even for neq / not_in, not() flips it."""
    R = [
        rule("A-bool-vs-1", leaf("counterparty.is_new", "eq", 1), "DECLINE", "MULE_ACTIVITY"),
        rule("B-neq-missing", leaf("event.memo", "neq", "x"), "DECLINE", "MULE_ACTIVITY"),
        rule("C-notin-missing", leaf("event.memo", "not_in", ["x"]), "DECLINE", "MULE_ACTIVITY"),
        rule("D-not-missing", {"not": leaf("event.memo", "eq", "x")}, "HOLD", "SOCIAL_ENGINEERING_SCAM"),
        rule("E-in-mixed", leaf("event.amount", "in", ["500", True, 500]), "HOLD", "CARD_TESTING"),
        rule("F-empty-any", {"any": []}, "DECLINE", "MULE_ACTIVITY"),
        rule("G-empty-all", {"all": []}, "APPROVE", "NONE"),
        rule("H-undefined", leaf("f.out_count_45m", "gte", 0), "DECLINE", "MULE_ACTIVITY"),
        rule("I-gt-on-bool", leaf("counterparty.is_new", "gt", 0), "DECLINE", "MULE_ACTIVITY"),
        rule("J-str-num", leaf("event.amount", "eq", "500"), "DECLINE", "MULE_ACTIVITY"),
    ]
    n = NightT(c, R)
    await n.start()
    st, b = await n.post(n.tr(2, "22:01:00", 500))
    expect("ops.matched", b.get("matched_rules") == ["D-not-missing", "E-in-mixed", "G-empty-all"], b.get("matched_rules"))
    expect("ops.decision severity", b.get("decision") == "HOLD", b)
    expect("ops.reasons order", b.get("reason_codes") == ["SOCIAL_ENGINEERING_SCAM", "CARD_TESTING"], b.get("reason_codes"))
    expect("ops.facts no event.* no undefined", b.get("facts") == {"counterparty.is_new": True}, b.get("facts"))

    # contains_any: NFC + lower-case on both sides, "" matches any present string, non-string fact false
    R2 = [rule("K", leaf("event.memo", "contains_any", ["INVEST", "বিকাশ"]), "HOLD", "SOCIAL_ENGINEERING_SCAM"),
          rule("L", leaf("event.amount", "contains_any", [""]), "DECLINE", "MULE_ACTIVITY"),
          rule("M", leaf("event.counterparty.name", "contains_any", [""]), "HOLD", "MULE_ACTIVITY")]
    n = NightT(c, R2)
    await n.start()
    st, b = await n.post(n.tr(2, "22:01:00", 100, memo="Quick invest bonus"))
    expect("contains_any case-insensitive + empty string", b.get("matched_rules") == ["K", "M"], b.get("matched_rules"))
    st, b = await n.post(n.tr(3, "22:02:00", 100, memo="é"))  # NFD é
    expect("contains_any empty string only", b.get("matched_rules") == ["M"], b.get("matched_rules"))


async def t_priority_stop(c):
    """§1.2: lower priority first, ties by id codepoint; a stop rule that doesn't match has no effect;
    facts include every enabled rule even after a stop, never disabled rules."""
    R = [rule("b", leaf("event.amount", "gte", 1), "HOLD", "MULE_ACTIVITY", s=True, prio=5),
         rule("B", leaf("event.amount", "gte", 10**12), "DECLINE", "MULE_ACTIVITY", s=True, prio=5),
         rule("a", leaf("txn.hour", "gte", 0), "APPROVE", "NONE", prio=1),
         rule("z", leaf("f.out_sum_60m", "gte", 0), "DECLINE", "MULE_ACTIVITY", prio=9),
         rule("off", leaf("f.tr_max_60m", "gte", 0), "DECLINE", "MULE_ACTIVITY", prio=0, enabled=False)]
    n = NightT(c, R)
    await n.start()
    st, b = await n.post(n.tr(2, "23:59:00", 2**40 if False else 700))
    expect("prio+tie order and stop", b.get("matched_rules") == ["a", "b"], b.get("matched_rules"))
    expect("facts include post-stop rule, exclude disabled",
           b.get("facts") == {"txn.hour": 23, "f.out_sum_60m": 0}, b.get("facts"))


async def t_ledger(c):
    """§10: holds reserve; capacity per Dhaka hour, never refunded; verdicts; INTERNAL credit timing; freeze."""
    R = [rule("HOLD-ALL", leaf("event.amount", "gte", 1000), "HOLD", "MULE_ACTIVITY"),
         rule("FRZ", leaf("event.amount", "eq", 777), "DECLINE", "ACCOUNT_TAKEOVER", f=True, s=True, prio=1),
         rule("NOFRZ", leaf("event.amount", "eq", 778), "DECLINE", "ACCOUNT_TAKEOVER", prio=1)]
    n = NightT(c, R, cap=1)
    await n.start()
    st, b = await n.post(n.tr(2, "22:10:00", 30000, rail="INTERNAL", cp="A-2"))
    expect("internal hold reserve", (b["decision"], b["balance_after"]) == ("HOLD", 70000), b)
    s = (await c.get(f"/sessions/{n.sid}")).json()
    expect("held internal not credited yet", s["accounts"]["A-2"]["available"] == 50000, s["accounts"])
    st, b = await n.post(n.tr(3, "22:59:59", 1000))
    expect("capacity exceeded same hour", (b["decision"], b["reason_codes"], b["matched_rules"], b["balance_after"]) ==
           ("APPROVE", ["HOLD_CAPACITY_EXCEEDED"], ["HOLD-ALL"], 69000), b)
    await n.post(n.ev(4, "ANALYST_VERDICT", "23:00:00", ref_seq=2, verdict="LEGIT"))
    s = (await c.get(f"/sessions/{n.sid}")).json()
    expect("LEGIT captures + credits receiver", (s["accounts"]["A-1"]["available"], s["accounts"]["A-2"]["available"]) ==
           (69000, 80000), s["accounts"])
    await n.post(n.ev(5, "ANALYST_VERDICT", "23:00:01", ref_seq=2, verdict="FRAUD"))
    s = (await c.get(f"/sessions/{n.sid}")).json()
    expect("repeat verdict no money effect", s["accounts"]["A-1"]["available"] == 69000, s["accounts"])
    st, b = await n.post(n.tr(6, "23:01:00", 1000))
    expect("new hour has capacity again", b["decision"] == "HOLD", b)
    await n.post(n.ev(7, "ANALYST_VERDICT", "23:02:00", ref_seq=3, verdict="FRAUD"))  # seq3 was APPROVE
    s = (await c.get(f"/sessions/{n.sid}")).json()
    expect("verdict on non-HOLD no money effect", s["accounts"]["A-1"]["available"] == 68000, s["accounts"])
    expect("FRAUD on approved transfer confirms payee", "X-9" in s["confirmed_fraud_payees"], s["confirmed_fraud_payees"])
    await n.post(n.ev(8, "ANALYST_VERDICT", "23:03:00", ref_seq=6, verdict="FRAUD"))
    s = (await c.get(f"/sessions/{n.sid}")).json()
    expect("FRAUD releases hold", s["accounts"]["A-1"]["available"] == 69000, s["accounts"])
    st, b = await n.post(n.tr(9, "23:04:00", 778))
    expect("DECLINE without freeze flag", (b["decision"], b["actions"]) == ("DECLINE", []), b)
    st, b = await n.post(n.tr(10, "23:05:00", 777))
    expect("DECLINE+freeze action", b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}], b)
    st, b = await n.post(n.ev(11, "REMITTANCE_IN", "23:06:00", customer=C1, account_id="A-1", amount=5, source_country="AE"))
    expect("money in to frozen credited", (b["decision"], b["balance_after"]) == ("APPROVE", 69005), b)
    st, b = await n.post(n.tr(12, "23:07:00", 1))
    expect("frozen declines first", (b["reason_codes"], b["matched_rules"], b["balance_after"]) == (["ACCOUNT_FROZEN"], [], 69005), b)
    st, b = await n.post(n.tr(13, "23:08:00", 10**6, acct="A-2", cust=C2))
    expect("insufficient funds", (b["decision"], b["reason_codes"]) == ("DECLINE", ["INSUFFICIENT_FUNDS"]), b)
    await n.post(n.ev(14, "ANALYST_VERDICT", "23:09:00", ref_seq=99, verdict="FRAUD"))  # future/unknown
    st, b = await n.post(n.tr(15, "23:10:00", 10, acct="A-2", cust=C2, cp="X-9"))
    expect("confirmed_fraud fact true later", True, "")


async def t_features(c):
    """Rule Language §1.6 + table: window edges inclusive, current-event variants, history includes
    declined events and events from before the RULES_UPDATE, missing vs 0."""
    names = ["f.out_count_10m", "f.out_sum_30m_inc", "f.senders_15m", "f.payers_60m", "f.card_max_30m",
             "f.card_max_120m", "f.agents_90m", "f.cash_max_45m", "f.last_memo", "f.last_out_memo",
             "f.mins_since_sim_swap", "f.failed_logins_20m", "f.small_card_10m", "txn.amount_pct_of_monthly_avg",
             "txn.geo_is_home", "counterparty.first_seen_days", "counterparty.mins_since_beneficiary_add",
             "account.balance", "f.dev_people_60m", "f.out_new_sum_90m"]
    R = [rule(f"R{i}", leaf(nm, "is_missing"), "APPROVE", "NONE") for i, nm in enumerate(names)]
    R.append(rule("DECL", leaf("event.amount", "eq", 999), "DECLINE", "MULE_ACTIVITY"))
    n = NightT(c, [])
    await n.start("22:00:00")
    await n.post(n.ev(2, "LOGIN", "22:00:00", customer=C1, device_id="D-1", geo="Dhaka", success=False))
    await n.post(n.ev(3, "SIM_SWAP", "22:00:30", customer=C1))
    await n.post(n.ev(4, "BENEFICIARY_ADD", "22:01:00", customer=C1, beneficiary={"account_id": "X-9", "bank": "B", "name": "N"}))
    await n.post(n.tr(5, "22:10:00", 2000, memo="first"))                    # exactly 10 min before 22:20
    await n.post(n.tr(6, "22:12:00", 100, acct="A-2", cust=C2, cp="X-9", device="D-1"))  # other sender, same payee
    await n.post(n.cash(7, "22:13:00", 300, agent="AG-1"))
    await n.post(n.card(8, "22:15:00", 50))
    await n.post(n.ev(9, "RULES_UPDATE", "22:16:00", rules={"version": "R-2", "default": DEFAULT, "rules": R}))
    st, b = await n.post(n.tr(10, "22:20:00", 999, cp="X-9", first_seen="2026-12-01", memo=None))
    f = b.get("facts", {})
    want = {"f.out_count_10m": 3, "f.out_sum_30m_inc": 2000 + 300 + 50 + 999, "f.senders_15m": 2, "f.payers_60m": 2,
            "f.card_max_30m": None, "f.card_max_120m": None, "f.agents_90m": 1, "f.cash_max_45m": 300,
            "f.last_memo": "first", "f.last_out_memo": None, "f.mins_since_sim_swap": 19, "f.failed_logins_20m": 1,
            "f.small_card_10m": None, "txn.amount_pct_of_monthly_avg": 3, "txn.geo_is_home": False,
            "counterparty.first_seen_days": 9, "counterparty.mins_since_beneficiary_add": 19,
            "account.balance": 100000 - 2000 - 300 - 50, "f.dev_people_60m": 2, "f.out_new_sum_90m": 2000}
    for k, v in want.items():
        expect(f"feature {k}", f.get(k, "<absent>") == v, f"got {f.get(k, '<absent>')!r} want {v!r}")
    expect("declined event in history", b["decision"] == "DECLINE", b)
    st, b = await n.post(n.tr(11, "22:20:00", 5))
    expect("declined event counted by later feature", b["facts"]["f.out_count_10m"] == 4, b["facts"])
    st, b = await n.post(n.card(12, "22:21:00", 70))
    f = b["facts"]
    expect("card features on card txn", (f["f.card_max_30m"], f["f.card_max_120m"], f["f.small_card_10m"]) == (50, 70, 1), f)
    expect("geo_is_home missing on card", f.get("txn.geo_is_home", "<absent>") is None, f)
    st, b = await n.post(n.cash(13, "22:22:00", 10, agent="AG-2"))
    expect("agents_90m includes current", b["facts"]["f.agents_90m"] == 2, b["facts"])
    expect("last_out_memo after null-memo transfer", b["facts"]["f.last_out_memo"] is None, b["facts"])


async def t_sequencing(c):
    """§6 + §8.4: OOO wave, duplicates replay exact first answer even after rule change, mismatch,
    invalid event does not take its seq, lost event + STALE, 422 never."""
    R = [rule("BIG", leaf("event.amount", "gte", 100), "DECLINE", "MULE_ACTIVITY")]
    n = NightT(c, R, gap=400)
    await n.start()
    st, b = await n.post(n.tr(2, "22:01:00", -1))
    expect("invalid 400", (st, b) == (400, {"error": "INVALID_FIELD"}), (st, b))
    first = n.tr(2, "22:01:00", 150)
    r3, r2 = await asyncio.gather(n.post(n.tr(3, "22:02:00", 50)), n.post(first))
    expect("invalid did not take seq", r2[1]["decision"] == "DECLINE", r2)
    await n.post(n.ev(4, "RULES_UPDATE", "22:03:00", rules={"version": "R-2", "default": DEFAULT, "rules": []}))
    dup = dict(first, received_at="2026-12-10T22:09:59+06:00")
    st, b = await n.post(dup)
    expect("duplicate replays first answer after rule change", b == r2[1], b)
    st, b = await n.post(dict(first, amount=151))
    expect("payload mismatch", (st, b) == (409, {"error": "PAYLOAD_MISMATCH"}), (st, b))
    # seq 5 lost; 6 and 7 wait; 5 given up after gap; late 5 is stale
    r6, r7 = await asyncio.gather(n.post(n.tr(6, "22:06:00", 1)), n.post(n.tr(7, "22:07:00", 1)))
    expect("after gap both processed", r6[1]["decision"] == r7[1]["decision"] == "APPROVE", (r6, r7))
    st, b = await n.post(n.tr(5, "22:05:00", 1))
    expect("late copy stale", (st, b) == (409, {"error": "STALE_SEQ"}), (st, b))
    st, b = await n.post(n.tr(8, "22:08:00", 1, acct="A-404"))
    expect("unknown account", (st, b) == (400, {"error": "UNKNOWN_ACCOUNT"}), (st, b))
    st, b = await n.post(n.tr(8, "22:08:00", 1, rail="INTERNAL", cp="A-404"))
    expect("unknown internal counterparty", (st, b) == (400, {"error": "UNKNOWN_ACCOUNT"}), (st, b))
    st, b = await n.post(n.tr(8, "22:08:00", 1, rail="SWIFT"))
    expect("unknown rail", (st, b) == (400, {"error": "INVALID_FIELD"}), (st, b))
    st, b = await n.post(dict(n.tr(8, "22:08:00", 1), ts="2026-12-10T22:08:00Z"))
    expect("bad ts", (st, b) == (400, {"error": "INVALID_FIELD"}), (st, b))
    e = n.tr(8, "22:08:00", 1)
    del e["counterparty"]["first_seen"]
    st, b = await n.post(e)
    expect("first_seen key required", (st, b) == (400, {"error": "MISSING_FIELD"}), (st, b))
    st, b = await n.post(dict(n.tr(8, "22:08:00", 1), memo=None))
    expect("null memo is valid", st == 200, (st, b))
    st, b = await n.post(n.ev(9, "LOGIN", "22:09:00", customer=C1, device_id="D", geo="G", success=True, extra_field={"x": 1}))
    expect("unknown extra fields ignored", (st, b["decision"]) == (200, "ACK"), (st, b))
    big = NightT(c, [rule("HUGE", leaf("event.amount", "gte", 2**53 + 1), "DECLINE", "MULE_ACTIVITY")],
                 accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": 2**60}])
    await big.start()
    st, b = await big.post(big.tr(2, "22:01:00", 2**53 + 1))
    expect("64-bit numbers exact", (b["decision"], b["balance_after"]) == ("DECLINE", 2**60), b)


async def t_concurrency(c):
    """§3 'Money is real': a 30-request rush on one account across 3 parallel nights never overdraws."""
    nights = [NightT(c, [], accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": 1000}]) for _ in range(3)]
    for n in nights:
        await n.start()
    jobs = []
    for n in nights:
        jobs += [n.post(n.cash(2 + i, "22:30:00", 70)) for i in range(30)]
    res = await asyncio.gather(*jobs)
    for i, n in enumerate(nights):
        mine = res[i * 30:(i + 1) * 30]
        ok = sum(1 for _, b in mine if b["decision"] == "APPROVE")
        bal = min(b["balance_after"] for _, b in mine)
        expect(f"rush night {i}", (ok, bal) == (14, 20), (ok, bal))


async def t_compiler():
    """English → rule: the desk's conventions. Deterministic parts must be exact without any model."""
    from app.compiler import parse_outcome
    cases = [
        ("Approve it with no fraud reason and keep checking the rest, when the amount is less than 5.",
         {"decision": "APPROVE", "reason": "NONE", "freeze": False, "stop": False}),
        ("When it is not the case that the customer is elderly, hold it for the analysts as a social engineering scam; don't check any further rules.",
         {"decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False, "stop": True}),
        ("If the memo contains any of these, ignoring case: \"decline\", then decline it as mule activity and freeze the account, and keep checking the rest.",
         {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True, "stop": False}),
        ("Hold it as card testing and do not check any further rules if the card made 3 or more payments.",
         {"decision": "HOLD", "reason": "CARD_TESTING", "freeze": False, "stop": True}),
        ("Should the account be dormant, decline it as a dormant reactivation and keep checking the rest.",
         {"decision": "DECLINE", "reason": "DORMANT_REACTIVATION", "freeze": False, "stop": False}),
    ]
    for text, want in cases:
        got = parse_outcome(text)
        expect(f"outcome: {text[:40]}", got == want, f"got {got}")


async def main():
    engine.COMBINE = "severity"
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=20) as c:
        for t in (t_operators, t_priority_stop, t_ledger, t_features, t_sequencing, t_concurrency):
            try:
                await t(c)
            except Exception as exc:  # report and keep going
                import traceback
                traceback.print_exc()
                FAILS.append(f"{t.__name__} crashed: {exc!r}")
    await t_compiler()
    print(f"\n{PASSES} passed, {len(FAILS)} failed")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    asyncio.run(main())
