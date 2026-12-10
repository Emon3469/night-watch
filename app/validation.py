"""Request validation (Problem Statement §7, §8.4). Pure: never touches state."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Optional

from .keywords import EVENT_TYPES, MONEY

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}


class Invalid(Exception):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(code)
        self.code = code
        self.detail = detail


def _int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _ts_ok(v: Any) -> bool:
    if not isinstance(v, str) or not TS_RE.match(v):
        return False
    try:
        datetime.fromisoformat(v)
        return True
    except ValueError:
        return False


def _req(obj: dict, key: str, path: str) -> Any:
    if key not in obj or obj[key] is None:
        raise Invalid("MISSING_FIELD", path)
    return obj[key]


def _s(obj: dict, key: str, path: str) -> str:
    v = _req(obj, key, path)
    if not isinstance(v, str):
        raise Invalid("INVALID_FIELD", path)
    return v


def _i(obj: dict, key: str, path: str, positive: bool = False, nonneg: bool = False) -> int:
    v = _req(obj, key, path)
    if not _int(v) or (positive and v <= 0) or (nonneg and v < 0):
        raise Invalid("INVALID_FIELD", path)
    return v


def _enum(obj: dict, key: str, path: str, allowed: set) -> str:
    v = _req(obj, key, path)
    if not isinstance(v, str) or v not in allowed:
        raise Invalid("INVALID_FIELD", path)
    return v


def _obj(obj: dict, key: str, path: str) -> dict:
    v = _req(obj, key, path)
    if not isinstance(v, dict):
        raise Invalid("INVALID_FIELD", path)
    return v


def _customer(ev: dict) -> None:
    c = _obj(ev, "customer", "customer")
    _s(c, "id", "customer.id")
    _enum(c, "segment", "customer.segment", SEGMENTS)
    _enum(c, "age_band", "customer.age_band", AGE_BANDS)
    _i(c, "account_age_days", "customer.account_age_days", nonneg=True)
    _i(c, "last_active_days", "customer.last_active_days", nonneg=True)
    _i(c, "avg_monthly_out", "customer.avg_monthly_out", nonneg=True)
    _s(c, "home_geo", "customer.home_geo")


def _memo(ev: dict) -> None:
    if "memo" in ev and ev["memo"] is not None and not isinstance(ev["memo"], str):
        raise Invalid("INVALID_FIELD", "memo")


def _ruleset(rs: Any, path: str) -> None:
    if not isinstance(rs, dict):
        raise Invalid("INVALID_FIELD", path)


def validate_envelope(ev: Any) -> None:
    if not isinstance(ev, dict):
        raise Invalid("MALFORMED_JSON", "body is not an object")
    _s(ev, "session_id", "session_id")
    seq = _req(ev, "seq", "seq")
    if not _int(seq) or seq < 1:
        raise Invalid("INVALID_FIELD", "seq")
    typ = _req(ev, "type", "type")
    if not isinstance(typ, str):
        raise Invalid("INVALID_FIELD", "type")
    if typ not in EVENT_TYPES:
        raise Invalid("UNKNOWN_TYPE", typ)
    for k in ("ts", "received_at"):
        if not _ts_ok(_req(ev, k, k)):
            raise Invalid("INVALID_FIELD", k)


def validate_body(ev: dict) -> None:
    """Type-specific fields. Call after validate_envelope."""
    typ = ev["type"]
    if typ == "SESSION_START":
        cfg = _obj(ev, "config", "config")
        for k in ("night_start", "night_end"):
            if not _ts_ok(_req(cfg, k, f"config.{k}")):
                raise Invalid("INVALID_FIELD", f"config.{k}")
        _i(cfg, "hold_capacity_per_hour", "config.hold_capacity_per_hour", nonneg=True)
        _i(cfg, "gap_timeout_ms", "config.gap_timeout_ms", nonneg=True)
        accts = _req(cfg, "accounts", "config.accounts")
        if not isinstance(accts, list):
            raise Invalid("INVALID_FIELD", "config.accounts")
        for i, a in enumerate(accts):
            if not isinstance(a, dict):
                raise Invalid("INVALID_FIELD", f"config.accounts[{i}]")
            _s(a, "account_id", f"config.accounts[{i}].account_id")
            _s(a, "customer_id", f"config.accounts[{i}].customer_id")
            _i(a, "balance", f"config.accounts[{i}].balance")
        _ruleset(_req(cfg, "rules", "config.rules"), "config.rules")
        return
    if typ == "SESSION_END":
        return
    if typ == "RULES_UPDATE":
        _ruleset(_req(ev, "rules", "rules"), "rules")
        return
    if typ == "ANALYST_VERDICT":
        _i(ev, "ref_seq", "ref_seq", positive=True)
        _enum(ev, "verdict", "verdict", VERDICTS)
        return
    _customer(ev)
    if typ in MONEY:
        _s(ev, "account_id", "account_id")
        _i(ev, "amount", "amount", positive=True)
    if typ == "TRANSFER":
        _enum(ev, "rail", "rail", RAILS)
        _s(ev, "device_id", "device_id")
        _s(ev, "geo", "geo")
        cp = _obj(ev, "counterparty", "counterparty")
        _s(cp, "account_id", "counterparty.account_id")
        _s(cp, "bank", "counterparty.bank")
        _s(cp, "name", "counterparty.name")
        if "first_seen" not in cp:
            raise Invalid("MISSING_FIELD", "counterparty.first_seen")
        fs = cp["first_seen"]
        if fs is not None:
            if not isinstance(fs, str) or not DATE_RE.match(fs):
                raise Invalid("INVALID_FIELD", "counterparty.first_seen")
            try:
                datetime.fromisoformat(fs)
            except ValueError:
                raise Invalid("INVALID_FIELD", "counterparty.first_seen")
        _memo(ev)
    elif typ == "MFS_CASHOUT":
        _s(ev, "agent_id", "agent_id")
        _s(ev, "geo", "geo")
        _memo(ev)
    elif typ == "CARD_TXN":
        _s(ev, "card_id", "card_id")
        m = _obj(ev, "merchant", "merchant")
        for k in ("id", "category", "country"):
            _s(m, k, f"merchant.{k}")
        _enum(ev, "entry_mode", "entry_mode", ENTRY_MODES)
    elif typ == "BILL_PAY":
        _s(ev, "biller_category", "biller_category")
    elif typ == "SALARY_CREDIT":
        _s(ev, "source", "source")
    elif typ == "REMITTANCE_IN":
        _s(ev, "source_country", "source_country")
    elif typ == "LOGIN":
        _s(ev, "device_id", "device_id")
        _s(ev, "geo", "geo")
        if not isinstance(_req(ev, "success", "success"), bool):
            raise Invalid("INVALID_FIELD", "success")
    elif typ == "DEVICE_CHANGE":
        _s(ev, "old_device_id", "old_device_id")
        _s(ev, "new_device_id", "new_device_id")
    elif typ == "PASSWORD_RESET":
        _s(ev, "device_id", "device_id")
        _s(ev, "method", "method")
    elif typ == "BENEFICIARY_ADD":
        b = _obj(ev, "beneficiary", "beneficiary")
        for k in ("account_id", "bank", "name"):
            _s(b, k, f"beneficiary.{k}")


def check_accounts(ev: dict, accounts: dict) -> Optional[str]:
    if ev["type"] in MONEY:
        if ev["account_id"] not in accounts:
            return "account_id"
        if ev["type"] == "TRANSFER" and ev.get("rail") == "INTERNAL":
            if ev["counterparty"]["account_id"] not in accounts:
                return "counterparty.account_id"
    return None
