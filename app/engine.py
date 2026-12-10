"""Per-night state, the decision pipeline (Problem Statement §10) and the sequencer (§6)."""
from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime
from typing import Any, Optional

from .compiler import compile_ruleset
from .evaluator import evaluate, facts_read, resolve_fact
from .keywords import ALL_FACTS, MONEY_IN, MONEY_OUT

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}
# How several matching non-stop rules combine. "severity": the strictest matched
# decision wins (DECLINE > HOLD > APPROVE). "first": the first match decides.
COMBINE = os.getenv("RULE_COMBINE", "severity")
REASONS_MODE = os.getenv("REASON_CODES", "all")  # all | decision


def epoch(ts: str) -> int:
    return int(datetime.fromisoformat(ts).timestamp())


JOURNAL_DIR = os.getenv("JOURNAL_DIR", os.path.join(os.path.dirname(__file__), "..", "journal"))
JOURNAL_ON = os.getenv("JOURNAL", "1") == "1"


def journal_path(sid: str) -> str:
    import hashlib
    return os.path.join(JOURNAL_DIR, hashlib.sha1(sid.encode("utf-8")).hexdigest() + ".jsonl")


def canon(ev: dict) -> str:
    """Payload identity for duplicate detection. received_at is network metadata."""
    return json.dumps({k: v for k, v in ev.items() if k != "received_at"}, sort_keys=True, ensure_ascii=False)


class Night:
    def __init__(self, sid: str, start_event: dict):
        cfg = start_event["config"]
        self.sid = sid
        self.created = time.time()
        self.touched = time.time()
        self.cfg = cfg
        self.gap_s = max(0, cfg.get("gap_timeout_ms", 1500)) / 1000.0
        self.hold_cap = cfg.get("hold_capacity_per_hour", 0)
        self.accounts: dict[str, dict] = {
            a["account_id"]: {"customer_id": a["customer_id"], "opening": a["balance"], "available": a["balance"]}
            for a in cfg["accounts"]}
        self.frozen: set[str] = set()
        self.holds: dict[int, dict] = {}            # seq -> open/closed hold
        self.hold_used: dict[str, int] = {}         # "YYYY-MM-DDTHH" -> holds taken
        self.fraud_payees: set[str] = set()
        self.history: list[dict] = []               # valid processed events, seq order
        self.by_seq: dict[int, dict] = {}
        self.ruleset: Optional[dict] = None
        self.ruleset_log: list[dict] = []           # audit: every ruleset that was live
        # sequencer
        self.next_seq = 1
        self.pending: dict[int, tuple[dict, str, asyncio.Future]] = {}
        self.responses: dict[int, tuple[int, dict, str]] = {}  # seq -> (status, body, canon)
        self.given_up: set[int] = set()
        self.draining = False
        self.timer: Optional[asyncio.TimerHandle] = None
        self.timer_seq: Optional[int] = None
        self.audit: list[dict] = []                 # decision log for /sessions/{id}/audit
        self.ended = False
        self.replaying = False
        self._jfh = None

    # -------------------------------------------------------------- journal
    def _journal(self, rec: dict) -> None:
        """Append-only log of accepted events and given-up slots: the night can be rebuilt by replay."""
        if not JOURNAL_ON or self.replaying:
            return
        try:
            if self._jfh is None:
                os.makedirs(JOURNAL_DIR, exist_ok=True)
                self._jfh = open(journal_path(self.sid), "a", encoding="utf-8")
            self._jfh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            self._jfh.flush()
        except OSError:
            pass

    def close_journal(self, delete: bool = False) -> None:
        try:
            if self._jfh:
                self._jfh.close()
            self._jfh = None
            if delete:
                os.remove(journal_path(self.sid))
        except OSError:
            pass

    @classmethod
    async def restore(cls, path: str) -> "Night | None":
        """Rebuild a night from its journal. Processing is deterministic, so every stored answer is reproduced."""
        with open(path, encoding="utf-8") as fh:
            recs = [json.loads(line) for line in fh if line.strip()]
        if not recs or recs[0].get("k") != "ev" or recs[0]["e"].get("type") != "SESSION_START":
            return None
        start = recs[0]["e"]
        night = cls(start["session_id"], start)
        night.replaying = True
        for r in recs:
            if r["k"] == "ev":
                ev = r["e"]
                status, body = await night.process(ev)
                night.responses[ev["seq"]] = (status, body, canon(ev))
                night.next_seq = ev["seq"] + 1
            elif r["k"] == "gap":
                night.given_up.add(r["seq"])
                night.next_seq = r["seq"] + 1
        night.replaying = False
        return night

    # ------------------------------------------------------------ sequencer
    async def submit(self, ev: dict) -> tuple[int, dict]:
        self.touched = time.time()
        seq, c = ev["seq"], canon(ev)
        if seq in self.responses:
            status, body, first = self.responses[seq]
            return (status, body) if first == c else (409, {"error": "PAYLOAD_MISMATCH"})
        if seq in self.pending:
            pev, pc, fut = self.pending[seq]
            if pc != c:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return await asyncio.shield(fut)
        if seq < self.next_seq or seq in self.given_up:
            return 409, {"error": "STALE_SEQ"}
        fut = asyncio.get_running_loop().create_future()
        self.pending[seq] = (ev, c, fut)
        await self.drain()
        return await asyncio.shield(fut)

    async def drain(self) -> None:
        if self.draining:
            return
        self.draining = True
        try:
            while self.next_seq in self.pending:
                ev, c, fut = self.pending.pop(self.next_seq)
                try:
                    status, body = await self.process(ev)
                except Exception as exc:  # a bug must not wedge the night
                    status, body = 200, dict(ACK)
                    self.audit.append({"seq": ev["seq"], "error": repr(exc)})
                self.responses[ev["seq"]] = (status, body, c)
                self._journal({"k": "ev", "e": ev})
                if not fut.done():
                    fut.set_result((status, body))
                self.next_seq += 1
        finally:
            self.draining = False
        self._arm_timer()

    def _arm_timer(self) -> None:
        if not self.pending or self.next_seq in self.pending:
            self._cancel_timer()
            return
        if self.timer is not None and self.timer_seq == self.next_seq:
            return
        self._cancel_timer()
        self.timer_seq = self.next_seq
        self.timer = asyncio.get_running_loop().call_later(self.gap_s, self._gap_expired, self.next_seq)

    def _cancel_timer(self) -> None:
        if self.timer is not None:
            self.timer.cancel()
        self.timer, self.timer_seq = None, None

    def _gap_expired(self, seq: int) -> None:
        self.timer, self.timer_seq = None, None
        if self.next_seq != seq or seq in self.pending or not self.pending:
            self._arm_timer() if not self.draining else None
            return
        if self.draining:
            self.timer = asyncio.get_running_loop().call_later(0.02, self._gap_expired, seq)
            self.timer_seq = seq
            return
        self.given_up.add(seq)           # the event is lost: never wait forever
        self._journal({"k": "gap", "seq": seq})
        self.next_seq += 1
        asyncio.ensure_future(self.drain())

    # ------------------------------------------------------------- pipeline
    async def process(self, ev: dict) -> tuple[int, dict]:
        typ = ev["type"]
        ev = dict(ev)
        ev["_t"] = epoch(ev["ts"])
        if typ == "SESSION_START":
            await self._load_rules(ev["config"]["rules"], ev)
            return self._store(ev, 200, dict(ACK))
        if typ == "RULES_UPDATE":
            await self._load_rules(ev["rules"], ev)
            return self._store(ev, 200, dict(ACK))
        if typ == "SESSION_END":
            self.ended = True
            return self._store(ev, 200, dict(ACK))
        if typ == "ANALYST_VERDICT":
            self._verdict(ev)
            return self._store(ev, 200, dict(ACK))
        if typ in MONEY_IN:
            acct = self.accounts[ev["account_id"]]
            acct["available"] += ev["amount"]
            body = {"decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [], "actions": [],
                    "balance_after": acct["available"],
                    "explanation": f"Incoming {typ} of {ev['amount']} Taka credited; money coming in is always approved."}
            return self._store(ev, 200, body)
        if typ in MONEY_OUT:
            return self._store(ev, 200, self._money_out(ev))
        return self._store(ev, 200, dict(ACK))

    def _store(self, ev: dict, status: int, body: dict) -> tuple[int, dict]:
        self.history.append(ev)
        self.by_seq[ev["seq"]] = ev
        return status, body

    async def _load_rules(self, rs: dict, ev: dict) -> None:
        compiled = await compile_ruleset(rs)
        self.ruleset = compiled
        self.ruleset_log.append({"seq": ev["seq"], "version": compiled.get("version"),
                                 "rules": [{k: r[k] for k in ("id", "priority", "when", "then", "stop", "source", "problems")}
                                           for r in compiled["rules"]]})

    def _verdict(self, ev: dict) -> None:
        ref = ev["ref_seq"]
        target = self.by_seq.get(ref)
        if target is None or ref >= ev["seq"]:
            return
        hold = self.holds.get(ref)
        if hold and hold["open"]:
            hold["open"] = False
            acct = self.accounts[hold["account_id"]]
            if ev["verdict"] == "FRAUD":
                acct["available"] += hold["amount"]          # released
                hold["result"] = "released"
            else:
                hold["result"] = "captured"                  # reservation becomes the debit
                if hold.get("credit_to"):
                    self.accounts[hold["credit_to"]]["available"] += hold["amount"]
        if ev["verdict"] == "FRAUD" and target.get("type") == "TRANSFER":
            self.fraud_payees.add(target["counterparty"]["account_id"])

    def _money_out(self, ev: dict) -> dict:
        aid, amt = ev["account_id"], ev["amount"]
        acct = self.accounts[aid]
        if aid in self.frozen:
            return {"decision": "DECLINE", "reason_codes": ["ACCOUNT_FROZEN"], "matched_rules": [], "actions": [],
                    "balance_after": acct["available"], "explanation": f"Account {aid} is frozen; every money-out event is declined."}
        if acct["available"] < amt:
            return {"decision": "DECLINE", "reason_codes": ["INSUFFICIENT_FUNDS"], "matched_rules": [], "actions": [],
                    "balance_after": acct["available"],
                    "explanation": f"Available balance {acct['available']} Taka is lower than the amount {amt} Taka."}

        # step 4: rule engine
        rs = self.ruleset or {"default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}
        ctx = {"available": acct["available"], "history": self.history, "fraud_payees": self.fraud_payees}
        cache: dict = {}
        t = ev["_t"]
        matched = []
        for r in rs["rules"]:
            if evaluate(r["when"], ev, t, ctx, cache):
                matched.append(r)
                if r["stop"]:
                    break
        if matched:
            if COMBINE == "first":
                decision = matched[0]["then"]["decision"]
            else:
                decision = max((m["then"]["decision"] for m in matched), key=lambda d: SEVERITY[d])
            src = matched if REASONS_MODE == "all" else [m for m in matched if m["then"]["decision"] == decision]
            reasons: list[str] = []
            for m in src:
                rc = m["then"]["reason"]
                if rc != "NONE" and rc not in reasons:
                    reasons.append(rc)
            reasons = reasons or ["NONE"]
        else:
            decision = rs["default"]["decision"]
            reasons = [rs["default"]["reason"]]
        matched_ids = [m["id"] for m in matched]

        # facts: every built-in fact and feature any enabled rule reads (not event.*)
        names: list[str] = []
        for r in rs["rules"]:
            facts_read(r["when"], names)
        facts = {n: resolve_fact(n, ev, t, ctx, cache) for n in names
                 if n in ALL_FACTS and not n.startswith("event.")}

        # step 5: hold capacity (by the Dhaka hour in which the event happened)
        bucket = ev["ts"][:13]
        if decision == "HOLD" and self.hold_used.get(bucket, 0) >= self.hold_cap:
            decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
        # step 6: freeze
        actions = []
        if decision == "DECLINE" and any(m["then"]["decision"] == "DECLINE" and m["then"]["freeze"] for m in matched):
            actions = [{"type": "FREEZE", "account_id": aid}]
            self.frozen.add(aid)
        # step 7: apply
        credit_to = None
        if ev["type"] == "TRANSFER" and ev.get("rail") == "INTERNAL":
            credit_to = ev["counterparty"]["account_id"]
        if decision == "APPROVE":
            acct["available"] -= amt
            if credit_to:
                self.accounts[credit_to]["available"] += amt
        elif decision == "HOLD":
            acct["available"] -= amt
            self.hold_used[bucket] = self.hold_used.get(bucket, 0) + 1
            self.holds[ev["seq"]] = {"account_id": aid, "amount": amt, "open": True, "credit_to": credit_to}

        body = {"decision": decision, "reason_codes": reasons, "matched_rules": matched_ids, "actions": actions,
                "balance_after": acct["available"], "facts": facts,
                "explanation": self._explain(ev, decision, reasons, matched, facts, rs)}
        self.audit.append({"seq": ev["seq"], "type": ev["type"], "account_id": aid, "amount": amt,
                           "available_before": ctx["available"], "decision": decision,
                           "matched_rules": matched_ids, "facts": facts, "ruleset": rs.get("version")})
        return body

    @staticmethod
    def _explain(ev, decision, reasons, matched, facts, rs) -> str:
        parts = [f"{ev['type']} of {ev['amount']} Taka from {ev['account_id']}: {decision}."]
        if reasons == ["HOLD_CAPACITY_EXCEEDED"]:
            parts.append("The rules asked for a hold but this hour's analyst capacity is used up, so it was approved.")
        if matched:
            for m in matched:
                parts.append(f"Rule {m['id']} matched ({m['then']['decision']} as {m['then']['reason']}"
                             f"{', freeze' if m['then']['freeze'] else ''}{', stop' if m['stop'] else ''}).")
        else:
            parts.append(f"No rule matched; ruleset {rs.get('version')} default applies.")
        if facts:
            parts.append("Facts: " + ", ".join(f"{k}={json.dumps(v)}" for k, v in facts.items()) + ".")
        return " ".join(parts)

    # ---------------------------------------------------------- inspection
    def snapshot(self) -> dict[str, Any]:
        return {
            "session_id": self.sid, "next_seq": self.next_seq, "ended": self.ended,
            "pending": sorted(self.pending), "given_up": sorted(self.given_up),
            "ruleset_version": (self.ruleset or {}).get("version"),
            "accounts": {k: {"available": v["available"], "opening": v["opening"], "frozen": k in self.frozen}
                         for k, v in self.accounts.items()},
            "open_holds": {s: h for s, h in self.holds.items() if h["open"]},
            "hold_capacity_used": self.hold_used, "confirmed_fraud_payees": sorted(self.fraud_payees),
            "events_processed": len(self.history),
        }
