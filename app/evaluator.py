"""Feature engine, built-in facts and the strict-typed condition evaluator."""
from __future__ import annotations

import unicodedata
from datetime import date
from typing import Any

from .keywords import BUILTINS, FEATURES, MONEY_OUT, Feature

MISSING = None  # the rule language has no third value: missing and null behave the same


def get_path(obj: Any, path: str) -> Any:
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _key_of(ev: dict, key: str) -> Any:
    if key == "account":
        return ev.get("account_id")
    if key == "customer":
        c = ev.get("customer")
        return c.get("id") if isinstance(c, dict) else None
    if key == "card":
        return ev.get("card_id")
    if key == "device":
        return ev.get("device_id")
    if key == "payee":
        cp = ev.get("counterparty")
        return cp.get("account_id") if isinstance(cp, dict) else None
    return None


def _tkey(v: Any):
    """Distinct-value key: values of different types differ (1 != True != '1')."""
    return (type(v).__name__, v)


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def compute_feature(f: Feature, ev: dict, t: int, history: list[dict]) -> Any:
    k = _key_of(ev, f.key)
    if k is None:
        return MISSING

    def qualifies(e: dict) -> bool:
        if e.get("type") not in f.types:
            return False
        ek = _key_of(e, f.key)
        if ek is None or _tkey(ek) != _tkey(k):
            return False
        return f.filt(e) if f.filt else True

    if f.kind in ("last", "mins_since"):
        for e in reversed(history):
            if qualifies(e):
                if f.kind == "mins_since":
                    return (t - e["_t"]) // 60
                v = get_path(e, f.value)
                return v  # None -> missing
        return MISSING

    lo = t - f.window * 60
    pool = [e for e in history if lo <= e["_t"] <= t and qualifies(e)]
    if f.include_current and qualifies(ev):
        pool.append(ev)

    if f.kind == "count":
        return len(pool)
    if f.kind == "sum":
        return sum(v for v in (get_path(e, f.value) for e in pool) if _is_int(v))
    if f.kind == "max":
        vals = [v for v in (get_path(e, f.value) for e in pool) if _is_int(v)]
        return max(vals) if vals else MISSING
    if f.kind == "distinct":
        return len({_tkey(v) for v in (get_path(e, f.value) for e in pool) if v is not None})
    return MISSING


def compute_builtin(name: str, ev: dict, t: int, ctx: dict) -> Any:
    typ = ev.get("type")
    out = typ in MONEY_OUT
    if name == "account.balance":
        return ctx.get("available") if out else MISSING
    if name == "txn.hour":
        return int(ev["ts"][11:13]) if out else MISSING
    if name == "txn.geo_is_home":
        if not out or ev.get("geo") is None:
            return MISSING
        return ev.get("geo") == get_path(ev, "customer.home_geo")
    if name == "txn.amount_pct_of_monthly_avg":
        if not out:
            return MISSING
        avg = get_path(ev, "customer.avg_monthly_out")
        avg = avg if _is_int(avg) else 0
        return (ev["amount"] * 100) // max(1, avg)
    if typ != "TRANSFER":
        return MISSING
    cp = ev.get("counterparty") or {}
    if name == "counterparty.is_new":
        return cp.get("first_seen") is None
    if name == "counterparty.first_seen_days":
        fs = cp.get("first_seen")
        if not isinstance(fs, str):
            return MISSING
        try:
            return (date.fromisoformat(ev["ts"][:10]) - date.fromisoformat(fs[:10])).days
        except ValueError:
            return MISSING
    if name == "counterparty.confirmed_fraud":
        return cp.get("account_id") in ctx.get("fraud_payees", set())
    if name == "counterparty.mins_since_beneficiary_add":
        cust = get_path(ev, "customer.id")
        payee = cp.get("account_id")
        for e in reversed(ctx.get("history", [])):
            if (e.get("type") == "BENEFICIARY_ADD" and get_path(e, "customer.id") == cust
                    and get_path(e, "beneficiary.account_id") == payee):
                return (t - e["_t"]) // 60
        return MISSING
    return MISSING


def resolve_fact(name: str, ev: dict, t: int, ctx: dict, cache: dict) -> Any:
    if name in cache:
        return cache[name]
    if name.startswith("event."):
        v = get_path(ev, name[6:])
    elif name in BUILTINS:
        v = compute_builtin(name, ev, t, ctx)
    elif name in FEATURES:
        v = compute_feature(FEATURES[name], ev, t, ctx.get("history", []))
    else:
        v = MISSING  # anything the keyword table does not define is missing
    cache[name] = v
    return v


# ---------------------------------------------------------------- operators

def _kind(v: Any) -> str:
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "num"
    if isinstance(v, str):
        return "str"
    if v is None:
        return "null"
    return "other"


def _same(a: Any, b: Any) -> bool:
    return _kind(a) == _kind(b) and a == b


def _norm(s: str) -> str:
    return unicodedata.normalize("NFC", s).lower()


def apply_op(op: str, fact: Any, value: Any) -> bool:
    if op == "is_missing":
        return fact is None
    if fact is None:
        return False
    if op == "eq":
        return _same(fact, value)
    if op == "neq":
        return _kind(fact) == _kind(value) and fact != value
    if op in ("gt", "gte", "lt", "lte"):
        if _kind(fact) != "num" or _kind(value) != "num":
            return False
        return {"gt": fact > value, "gte": fact >= value, "lt": fact < value, "lte": fact <= value}[op]
    if op in ("in", "not_in"):
        if not isinstance(value, list) or _kind(fact) not in ("num", "str", "bool"):
            return False
        hit = any(_same(fact, x) for x in value)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if not isinstance(fact, str) or not isinstance(value, list):
            return False
        nf = _norm(fact)
        return any(isinstance(x, str) and _norm(x) in nf for x in value)
    return False


def evaluate(cond: Any, ev: dict, t: int, ctx: dict, cache: dict) -> bool:
    if not isinstance(cond, dict):
        return False
    if "all" in cond:
        return all(evaluate(c, ev, t, ctx, cache) for c in cond["all"] or [])
    if "any" in cond:
        return any(evaluate(c, ev, t, ctx, cache) for c in cond["any"] or [])
    if "not" in cond:
        return not evaluate(cond["not"], ev, t, ctx, cache)
    if "fact" in cond:
        fact = resolve_fact(cond["fact"], ev, t, ctx, cache)
        return apply_op(cond.get("op", ""), fact, cond.get("value"))
    return False


def facts_read(cond: Any, out: list) -> list:
    """Collect fact keywords read by a condition, in first-seen order."""
    if isinstance(cond, dict):
        if "fact" in cond:
            if cond["fact"] not in out:
                out.append(cond["fact"])
        for k in ("all", "any"):
            for c in cond.get(k) or []:
                facts_read(c, out)
        if "not" in cond:
            facts_read(cond["not"], out)
    return out
