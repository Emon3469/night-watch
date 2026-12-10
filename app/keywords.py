"""The Night Watch keyword table (Rule Language §2), as data.

One source of truth: the feature engine computes from FEATURES, the compiler
prompt is rendered from the same table, and the verifier only accepts names
that appear here.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional

OUT4 = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")
MONEY_IN = ("SALARY_CREDIT", "REMITTANCE_IN")
MONEY_OUT = OUT4
MONEY = MONEY_IN + MONEY_OUT

EVENT_TYPES = {
    "ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE",
    "LOGIN", "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "RULES_UPDATE",
    "SALARY_CREDIT", "SESSION_END", "SESSION_START", "SIM_SWAP", "TRANSFER",
}

EVENT_FIELDS = {
    "event.type": "The event type.",
    "event.amount": "The amount in whole Taka (money events).",
    "event.account_id": "The customer's own account at the bank (money events).",
    "event.customer.id": "The customer.",
    "event.customer.segment": "Customer segment: STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY or GENERAL.",
    "event.customer.age_band": "Customer age band: 18-25, 26-35, 36-45, 46-59 or 60+.",
    "event.customer.account_age_days": "Days since the customer's account was opened.",
    "event.customer.last_active_days": "Days since the customer was last active before tonight.",
    "event.customer.avg_monthly_out": "The customer's average monthly outgoing amount in Taka.",
    "event.customer.home_geo": "The customer's usual city or district.",
    "event.geo": "Where this event was made (transfer, MFS cash-out, login).",
    "event.device_id": "The device used (transfer, login, password reset).",
    "event.rail": "The transfer rail: NPSB, BEFTN, RTGS or INTERNAL.",
    "event.memo": "Free text the customer wrote on a transfer or MFS cash-out; may be absent or null.",
    "event.counterparty.account_id": "The payee's account (transfer).",
    "event.counterparty.bank": "The payee's bank (transfer).",
    "event.counterparty.name": "The payee's name (transfer).",
    "event.counterparty.first_seen": "The date this customer first paid this payee, or null if never (transfer).",
    "event.agent_id": "The MFS agent who paid the cash out.",
    "event.card_id": "The card used (card payment).",
    "event.merchant.id": "The merchant (card payment).",
    "event.merchant.category": "What the merchant sells, e.g. GROCERY (card payment).",
    "event.merchant.country": "The merchant's country, e.g. BD (card payment).",
    "event.entry_mode": "How the card was used: ONLINE or POS.",
    "event.biller_category": "What kind of bill, e.g. ELECTRICITY (bill payment).",
    "event.source": "Who paid the salary (salary credit).",
    "event.source_country": "Where the remittance came from (incoming remittance).",
    "event.success": "Whether the login worked (login).",
    "event.old_device_id": "The device before the change (device change).",
    "event.new_device_id": "The device after the change (device change).",
    "event.method": "How the password was reset, e.g. SMS_OTP or CALL_CENTER (password reset).",
    "event.beneficiary.account_id": "The account saved as a payee (beneficiary add).",
    "event.beneficiary.bank": "The saved payee's bank (beneficiary add).",
    "event.beneficiary.name": "The saved payee's name (beneficiary add).",
    "event.ref_seq": "The seq of the earlier event the verdict is about (analyst verdict).",
    "event.verdict": "FRAUD or LEGIT (analyst verdict).",
}

BUILTINS = {
    "account.balance": "What the customer could still spend from account_id just before this event. Money-out events only.",
    "txn.hour": "The hour a clock in Dhaka showed when the event happened, 0-23. Money-out events only.",
    "txn.geo_is_home": "Whether geo is exactly customer.home_geo. Money-out events that carry a geo.",
    "txn.amount_pct_of_monthly_avg": "floor(amount x 100 / max(1, avg_monthly_out)). Money-out events only.",
    "counterparty.is_new": "Whether this is a transfer to a payee this customer has never paid before (first_seen is null). Transfers only.",
    "counterparty.first_seen_days": "How many days ago (Dhaka calendar) the customer first paid this payee. Missing if never. Transfers only.",
    "counterparty.confirmed_fraud": "Whether the bank's analysts have confirmed this payee as a fraudster (FRAUD verdict on an earlier transfer to it). Transfers only.",
    "counterparty.mins_since_beneficiary_add": "Full minutes since this customer last added this payee as a beneficiary. Missing if never. Transfers only.",
}


@dataclass(frozen=True)
class Feature:
    name: str
    kind: str                     # count | sum | max | distinct | last | mins_since
    types: tuple
    key: str                      # account | customer | card | device | payee
    window: Optional[int] = None  # minutes, None = whole night
    include_current: bool = False
    filt: Optional[Callable[[dict], bool]] = None
    value: Optional[str] = None   # dotted path of the value (sum/max/distinct/last)
    desc: str = ""


def _fail(e: dict) -> bool:
    return e.get("success") is False


def _ok(e: dict) -> bool:
    return e.get("success") is True


def _big(e: dict) -> bool:
    a = e.get("amount")
    return isinstance(a, int) and not isinstance(a, bool) and a >= 10000


def _small(e: dict) -> bool:
    a = e.get("amount")
    return isinstance(a, int) and not isinstance(a, bool) and a <= 100


def _new_payee(e: dict) -> bool:
    cp = e.get("counterparty")
    return not isinstance(cp, dict) or cp.get("first_seen") is None


_F: list[Feature] = [
    Feature("f.agents_90m", "distinct", ("MFS_CASHOUT",), "account", 90, True, value="agent_id",
            desc="Number of different MFS agents among MFS cash-outs of the same account in the 90 minutes before this event; the current event also counts."),
    Feature("f.bills_20m", "count", ("BILL_PAY",), "account", 20,
            desc="Number of earlier bill payments of the same account in the 20 minutes before this event (current not counted)."),
    Feature("f.card_30m", "count", ("CARD_TXN",), "card", 30,
            desc="Number of earlier card payments of the same card in the 30 minutes before this event (current not counted)."),
    Feature("f.card_cnt_5m", "count", ("CARD_TXN",), "card", 5,
            desc="Number of earlier card payments of the same card in the 5 minutes before this event (current not counted)."),
    Feature("f.card_count_10m", "count", ("CARD_TXN",), "card", 10,
            desc="Number of earlier card payments of the same card in the 10 minutes before this event (current not counted)."),
    Feature("f.card_max_120m", "max", ("CARD_TXN",), "card", 120, True, value="amount",
            desc="Largest amount among card payments of the same card in the 120 minutes before this event; the current event also counts. Missing if none."),
    Feature("f.card_max_30m", "max", ("CARD_TXN",), "card", 30, value="amount",
            desc="Largest amount among earlier card payments of the same card in the 30 minutes before this event (current not counted). Missing if none."),
    Feature("f.card_txn_15m", "count", ("CARD_TXN",), "card", 15,
            desc="Number of earlier card payments of the same card in the 15 minutes before this event (current not counted)."),
    Feature("f.cash_count_60m", "count", ("MFS_CASHOUT",), "customer", 60,
            desc="Number of earlier MFS cash-outs of the same CUSTOMER in the 60 minutes before this event (current not counted)."),
    Feature("f.cash_max_45m", "max", ("MFS_CASHOUT",), "account", 45, value="amount",
            desc="Largest amount among earlier MFS cash-outs of the same account in the 45 minutes before this event (current not counted). Missing if none."),
    Feature("f.cashouts_10m", "count", ("MFS_CASHOUT",), "account", 10,
            desc="Number of earlier MFS cash-outs of the same ACCOUNT in the 10 minutes before this event (current not counted)."),
    Feature("f.cp_senders_30m", "distinct", ("TRANSFER",), "payee", 30, True, value="account_id",
            desc="Number of different sending accounts among transfers to the same payee account in the 30 minutes before this event; the current event also counts."),
    Feature("f.cust_amt_60m", "sum", ("TRANSFER", "LOGIN"), "customer", 60, value="amount",
            desc="Sum of amount over earlier transfers or logins of the same customer in the 60 minutes before this event (current not counted)."),
    Feature("f.dev_big_60m", "count", ("TRANSFER", "MFS_CASHOUT"), "device", 60, filt=_big,
            desc="Number of earlier transfers or MFS cash-outs from the same device with amount at least 10000 in the 60 minutes before this event (current not counted)."),
    Feature("f.dev_fail_30m", "count", ("LOGIN",), "device", 30, filt=_fail,
            desc="Number of earlier failed logins on the same DEVICE in the 30 minutes before this event (current not counted)."),
    Feature("f.dev_people_60m", "distinct", ("LOGIN", "TRANSFER"), "device", 60, value="customer.id",
            desc="Number of different customers among earlier logins or transfers on the same device in the 60 minutes before this event (current not counted)."),
    Feature("f.devices_60m", "distinct", ("LOGIN",), "customer", 60, value="device_id",
            desc="Number of different devices among earlier logins of the same customer in the 60 minutes before this event (current not counted)."),
    Feature("f.failed_25m", "count", ("LOGIN",), "customer", 25, filt=_fail,
            desc="Number of earlier failed logins of the same customer in the 25 minutes before this event (current not counted)."),
]
for _n in (20, 30, 45, 60):
    _F.append(Feature(f"f.failed_logins_{_n}m", "count", ("LOGIN",), "customer", _n, filt=_fail,
                      desc=f"Number of earlier failed logins of the same customer in the {_n} minutes before this event (current not counted)."))
_F += [
    Feature("f.last_memo", "last", ("TRANSFER",), "account", value="memo",
            desc="The memo of the latest earlier TRANSFER of the same account. Missing if none or it has no memo."),
    Feature("f.last_out_memo", "last", ("TRANSFER", "MFS_CASHOUT"), "account", value="memo",
            desc="The memo of the latest earlier transfer or MFS cash-out of the same account. Missing if none or it has no memo."),
    Feature("f.last_reset_method", "last", ("PASSWORD_RESET",), "customer", value="method",
            desc="The method of the latest earlier password reset of the same customer. Missing if none."),
    Feature("f.mins_since_device_change", "mins_since", ("DEVICE_CHANGE",), "customer",
            desc="Whole minutes since the latest earlier device change of the same customer. Missing if none."),
    Feature("f.mins_since_fail", "mins_since", ("LOGIN",), "customer", filt=_fail,
            desc="Whole minutes since the latest earlier FAILED login of the same customer. Missing if none."),
    Feature("f.mins_since_login", "mins_since", ("LOGIN",), "customer", filt=_ok,
            desc="Whole minutes since the latest earlier SUCCESSFUL login of the same customer. Missing if none."),
    Feature("f.mins_since_out", "mins_since", OUT4, "account",
            desc="Whole minutes since the latest earlier outgoing payment (transfer, MFS cash-out, card payment or bill payment) of the same account. Missing if none."),
    Feature("f.mins_since_reset", "mins_since", ("PASSWORD_RESET",), "customer",
            desc="Whole minutes since the latest earlier password reset of the same customer. Missing if none."),
    Feature("f.mins_since_sim_swap", "mins_since", ("SIM_SWAP",), "customer",
            desc="Whole minutes since the latest earlier SIM swap of the same customer. Missing if none."),
    Feature("f.new_device", "last", ("DEVICE_CHANGE",), "customer", value="new_device_id",
            desc="The new device id of the latest earlier device change of the same customer. Missing if none."),
    Feature("f.out_cnt_60m", "count", OUT4, "account", 60,
            desc="Number of earlier outgoing payments (transfers, MFS cash-outs, card payments or bill payments) of the same account in the 60 minutes before this event (current not counted)."),
]
for _n in (10, 15, 20, 25, 30):
    _F.append(Feature(f"f.out_count_{_n}m", "count", OUT4, "account", _n,
                      desc=f"Number of earlier outgoing payments (transfers, MFS cash-outs, card payments or bill payments) of the same account in the {_n} minutes before this event (current not counted)."))
_F += [
    Feature("f.out_new_sum_90m", "sum", ("TRANSFER",), "account", 90, filt=_new_payee, value="amount",
            desc="Sum of amount over earlier transfers of the same account to never-before-paid payees (first_seen null) in the 90 minutes before this event (current not counted)."),
    Feature("f.out_sum_30m_inc", "sum", OUT4, "account", 30, True, value="amount",
            desc="Sum of amount over outgoing payments (four kinds) of the same account in the 30 minutes before this event; the CURRENT event ALSO counts."),
]
for _n in (15, 30, 60, 90):
    _F.append(Feature(f"f.out_sum_{_n}m", "sum", OUT4, "account", _n, value="amount",
                      desc=f"Sum of amount over earlier outgoing payments (transfers, MFS cash-outs, card payments or bill payments) of the same account in the {_n} minutes before this event (current not counted)."))
_F += [
    Feature("f.payers_60m", "distinct", ("TRANSFER",), "payee", 60, value="account_id",
            desc="Number of different sending accounts among earlier transfers to the same payee account in the 60 minutes before this event (current NOT counted)."),
    Feature("f.senders_15m", "distinct", ("TRANSFER",), "payee", 15, True, value="account_id",
            desc="Number of different sending accounts among transfers to the same payee account in the 15 minutes before this event; the current event also counts."),
    Feature("f.senders_to_cp_60m", "distinct", ("TRANSFER",), "payee", 60, True, value="account_id",
            desc="Number of different sending accounts among transfers to the same payee account in the 60 minutes before this event; the current event ALSO counts."),
    Feature("f.small_card_10m", "count", ("CARD_TXN",), "card", 10, filt=_small,
            desc="Number of earlier card payments of the same card with amount at most 100 in the 10 minutes before this event (current not counted)."),
    Feature("f.tr_max_60m", "max", ("TRANSFER",), "account", 60, value="amount",
            desc="Largest amount among earlier TRANSFERS of the same account in the 60 minutes before this event (current not counted). Missing if none."),
]

FEATURES: dict[str, Feature] = {f.name: f for f in _F}

ALL_FACTS = set(EVENT_FIELDS) | set(BUILTINS) | set(FEATURES)

DECISIONS = ("APPROVE", "HOLD", "DECLINE")
REASONS = ("ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING",
           "DORMANT_REACTIVATION", "NONE")
OPS = ("eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing")


def keyword_table_text() -> str:
    lines = ["EVENT FIELDS (read from the current event):"]
    lines += [f"- {k}: {v}" for k, v in EVENT_FIELDS.items()]
    lines.append("\nBUILT-IN FACTS:")
    lines += [f"- {k}: {v}" for k, v in BUILTINS.items()]
    lines.append("\nFEATURES (computed from tonight's history; windows include both ends):")
    lines += [f"- {f.name}: {f.desc}" for f in _F]
    return "\n".join(lines)
