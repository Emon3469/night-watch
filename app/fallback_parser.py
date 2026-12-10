"""Deterministic fallback parser for rule conditions.

Deliberately conservative: it only answers when every clause of the condition
maps to a known pattern and the grouping is a plain conjunction or a single
"either ... or". Anything else returns None and the LLM (or nothing) decides.
It is also used as an independent second opinion on LLM output.
"""
from __future__ import annotations

import re
from typing import Any, Optional

_OUTCOME_CUT = re.compile(
    r"(,?\s*(then|so)?\s*(decline|hold|approve)\s+it\b.*$)|(^.*?\b(decline|hold|approve)\s+it\b[^.]*?\bwhen\b)",
    re.S)


def _cmp(s: str) -> Optional[tuple[str, int]]:
    pats = [
        (r"(-?\d+)\s*(?:taka|minutes?|times?|days?|%|percent)?\s*(?:ago\s+)?or more", "gte"),
        (r"at least\s+(-?\d+)", "gte"),
        (r"(-?\d+)\s*(?:taka|minutes?|times?|days?)?\s*(?:ago\s+)?or less", "lte"),
        (r"no more than\s+(-?\d+)", "lte"),
        (r"more than\s+(-?\d+)", "gt"),
        (r"less than\s+(-?\d+)", "lt"),
    ]
    for p, op in pats:
        m = re.search(p, s)
        if m:
            return op, int(m.group(1))
    return None


def _atom(s: str) -> Optional[dict]:
    s = s.strip().lower()
    if not s:
        return None
    if re.search(r"never paid before|never sent money to before|new payee", s) and not _cmp(s):
        return {"fact": "counterparty.is_new", "op": "eq", "value": True}
    c = _cmp(s)
    if c is None:
        return None
    op, v = c
    win = re.search(r"in the (\d+) minutes before", s)
    n = int(win.group(1)) if win else None
    if "sim" in s and "swap" in s:
        return {"fact": "f.mins_since_sim_swap", "op": op, "value": v}
    if "password" in s and "reset" in s and "minutes ago" in s:
        return {"fact": "f.mins_since_reset", "op": op, "value": v}
    if "device" in s and "chang" in s and "minutes ago" in s:
        return {"fact": "f.mins_since_device_change", "op": op, "value": v}
    if ("failed to log in" in s or "failed login" in s) and n is not None and "device" not in s:
        if n == 25:
            return {"fact": "f.failed_25m", "op": op, "value": v}
        if n in (20, 30, 45, 60):
            return {"fact": f"f.failed_logins_{n}m", "op": op, "value": v}
        return {"fact": f"undefined.failed_logins_{n}m", "op": op, "value": v}
    if "outgoing payment" in s and n is not None and "including this one" not in s:
        if re.search(r"\b(total|sum|add up|worth)\b", s):
            return {"fact": f"f.out_sum_{n}m" if n in (15, 30, 60, 90) else f"undefined.out_sum_{n}m", "op": op, "value": v}
        if n == 60:
            return {"fact": "f.out_cnt_60m", "op": op, "value": v}
        return {"fact": f"f.out_count_{n}m" if n in (10, 15, 20, 25, 30) else f"undefined.out_count_{n}m", "op": op, "value": v}
    if re.search(r"\bthe amount\b|\bamount is\b|\bfor (\d+) taka or more\b", s) and n is None:
        return {"fact": "event.amount", "op": op, "value": v}
    if "dormant" in s or "last active" in s or "inactive" in s:
        return {"fact": "event.customer.last_active_days", "op": op, "value": v}
    if "account" in s and ("opened" in s or "account age" in s or "old" in s) and "days" in s:
        return {"fact": "event.customer.account_age_days", "op": op, "value": v}
    if "balance" in s:
        return {"fact": "account.balance", "op": op, "value": v}
    if "monthly" in s and ("percent" in s or "%" in s):
        return {"fact": "txn.amount_pct_of_monthly_avg", "op": op, "value": v}
    return None


def parse_condition(text: str) -> Optional[dict]:
    t = text.replace("’", "'").strip()
    if '"' in t or re.search(r"\b(not the case|none of|one of|missing|contains|is not equal|something other)\b", t, re.I):
        return None  # leave anything beyond simple comparisons to the model
    body = _OUTCOME_CUT.sub("", t).strip()
    body = re.sub(r"^(if|when)\s+", "", body, flags=re.I)
    body = re.sub(r"^.*?\bcome together:\s*", "", body, flags=re.I)
    body = re.sub(r"\.\s*once that matches.*$", "", body, flags=re.I | re.S).rstrip(" .,")
    # one optional "either A or B" group, always last in the desk's phrasing
    any_grp = None
    m = re.search(r"\beither\s+(.*)$", body, re.I | re.S)
    if m:
        parts = re.split(r"\s+or\s+(?=(?:the|this|it|they|their|account|customer)\b)", m.group(1), maxsplit=1)
        if len(parts) != 2:
            return None
        a, b = _atom(parts[0]), _atom(parts[1])
        if not a or not b:
            return None
        any_grp = {"any": [a, b]}
        body = body[:m.start()]
        body = re.sub(r"(,?\s*and\s*)?(on top of (both of )?th(ose|em)|also)?\s*$", "", body, flags=re.I)
    elif re.search(r"\bor\b(?!\s+(more|less)\b)", re.sub(r"\([^)]*\)", "", body)):
        return None
    clauses = [c for c in re.split(r",\s*and\s+|\s+and\s+|,\s+", body) if c.strip()]
    atoms: list[Any] = []
    for c in clauses:
        a = _atom(c)
        if a is None:
            return None
        atoms.append(a)
    if any_grp:
        atoms.append(any_grp)
    if not atoms:
        return None
    return atoms[0] if len(atoms) == 1 else {"all": atoms}
