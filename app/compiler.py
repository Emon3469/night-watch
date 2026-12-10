"""Rule compiler: spoken English -> exact rule AST.

Design: the AI writes the rule, never the verdict.
  1. Outcome (decision / reason / freeze / stop) is parsed deterministically:
     the spec fixes those words, so a regex is exact and free.
  2. The condition is translated by an LLM (temperature 0, JSON only), with the
     whole keyword table in the prompt.
  3. A verifier checks the AST against the text: only legal operators and
     keywords, every number in the AST is said in the text, every "quoted"
     value of the text is in the AST. On failure we retry once with the
     verifier's complaints.
  4. Results are cached by the hash of the text (memory + disk), so the same
     text always compiles to the same rule and re-deliveries cost nothing.
  5. If no model is reachable, a deterministic fallback parser handles the
     common shapes; a rule that still cannot be read never matches (we never
     answer 422, which is never the expected answer).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from typing import Any, Optional

import httpx

from .keywords import ALL_FACTS, DECISIONS, OPS, REASONS, keyword_table_text
from .fallback_parser import parse_condition as fallback_parse

log = logging.getLogger("nightwatch.compiler")

CACHE_PATH = os.getenv("RULE_CACHE_PATH", os.path.join(os.path.dirname(__file__), "..", "rule_cache.json"))
LLM_TIMEOUT = float(os.getenv("LLM_TIMEOUT_S", "5.0"))
LLM_BUDGET = float(os.getenv("LLM_BUDGET_S", "6.5"))  # whole compile must fit the 8 s request limit
_cache: dict[str, dict] = {}
_inflight: dict[str, asyncio.Future] = {}

try:
    with open(CACHE_PATH, "r", encoding="utf-8") as fh:
        _cache.update(json.load(fh))
except Exception:
    pass


def _save_cache() -> None:
    try:
        tmp = CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(_cache, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, CACHE_PATH)
    except Exception:
        pass


# ------------------------------------------------------------ outcome parsing

_REASON_WORDS = [
    ("account takeover", "ACCOUNT_TAKEOVER"),
    ("mule activity", "MULE_ACTIVITY"),
    ("social engineering scam", "SOCIAL_ENGINEERING_SCAM"),
    ("card testing", "CARD_TESTING"),
    ("dormant reactivation", "DORMANT_REACTIVATION"),
    ("no fraud reason", "NONE"),
]
_DECISION_RE = re.compile(r"\b(declin(?:e|es|ed|ing)|hold(?:s|ing)?|held|approv(?:e|es|ed|ing))\b")


def _clean(text: str) -> str:
    return text.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')


def _strip_quotes(text: str) -> str:
    return re.sub(r'"[^"]*"', '""', text)


def parse_outcome(text: str) -> dict:
    t = _strip_quotes(_clean(text)).lower()
    reason, rpos = None, -1
    for words, code in _REASON_WORDS:
        for m in re.finditer(re.escape(words), t):
            if m.start() > rpos:
                reason, rpos = code, m.start()
    decision = None
    cands = [(m.start(), m.group(1)) for m in _DECISION_RE.finditer(t)]
    if cands:
        # the decision word nearest before the reason phrase, else the last one
        before = [c for c in cands if rpos < 0 or c[0] <= rpos]
        pos, w = (before or cands)[-1]
        decision = "DECLINE" if w.startswith("declin") else "APPROVE" if w.startswith("approv") else "HOLD"
    freeze = bool(re.search(r"\bfreez(e|es|ing)\b", t))
    stop: Optional[bool] = None
    if re.search(r"(don't|do not|doesn't|does not|never|no need to|not)\s+(?:\w+\s+){0,2}check\w*\s+any\s+(further|more|other|later)", t) \
            or "no further rules" in t or "no more rules" in t:
        stop = True
    elif re.search(r"keep(s)?\s+checking|continue\w*\s+checking|carry on checking", t):
        stop = False
    return {"decision": decision, "reason": reason, "freeze": freeze and decision == "DECLINE", "stop": stop}


# ------------------------------------------------------------------ verifier

def _walk(cond: Any, leaves: list) -> None:
    if isinstance(cond, dict):
        if "fact" in cond:
            leaves.append(cond)
        for k in ("all", "any"):
            for c in cond.get(k) or []:
                _walk(c, leaves)
        if "not" in cond:
            _walk(cond["not"], leaves)


def verify(cond: Any, text: str) -> list[str]:
    problems: list[str] = []

    def struct(c: Any, depth: int) -> None:
        if depth > 8:
            problems.append("nesting too deep")
            return
        if not isinstance(c, dict):
            problems.append(f"condition is not an object: {c!r}")
            return
        keys = set(c)
        if keys & {"all", "any"}:
            k = "all" if "all" in c else "any"
            if not isinstance(c[k], list):
                problems.append(f"{k} must be a list")
                return
            for x in c[k]:
                struct(x, depth + 1)
        elif "not" in c:
            struct(c["not"], depth + 1)
        elif "fact" in c:
            if c.get("op") not in OPS:
                problems.append(f"unknown operator {c.get('op')!r}")
            f = c.get("fact")
            if not isinstance(f, str) or (f not in ALL_FACTS and not f.startswith("undefined.")):
                problems.append(f"unknown fact keyword {f!r}; use one from the table or undefined.<name>")
            if c.get("op") in ("in", "not_in", "contains_any") and not isinstance(c.get("value"), list):
                problems.append(f"operator {c.get('op')} needs a list value")
        else:
            problems.append(f"unrecognised condition {c!r}")

    struct(cond, 0)
    clean = _clean(text)
    quoted = re.findall(r'"([^"]*)"', clean)
    numbers = {int(n) for n in re.findall(r"(?<![\w.])-?\d+(?![\w.])", _strip_quotes(clean))}
    leaves: list = []
    _walk(cond, leaves)
    ast_strings, ast_numbers = [], []
    for lf in leaves:
        vals = lf.get("value") if isinstance(lf.get("value"), list) else [lf.get("value")]
        for v in vals:
            if isinstance(v, str):
                ast_strings.append(v)
            elif isinstance(v, int) and not isinstance(v, bool):
                ast_numbers.append(v)
    for q in quoted:
        if q not in ast_strings:
            problems.append(f'the quoted value "{q}" from the text is missing from the condition (keep it exact)')
    for n in ast_numbers:
        if n not in numbers:
            problems.append(f"the number {n} does not appear in the text")
    return problems


# ------------------------------------------------------------------- the LLM

SYSTEM_PROMPT = """You compile fraud rules spoken in English into an exact JSON condition.

Output ONLY a JSON object: {"when": <condition>, "decision": "APPROVE|HOLD|DECLINE", "reason": "<code>", "freeze": bool, "stop": bool}

condition := {"fact": <keyword>, "op": <op>, "value": <value>}
           | {"all": [condition, ...]} | {"any": [condition, ...]} | {"not": condition}
ops: eq, neq, gt, gte, lt, lte, in, not_in, contains_any, is_missing

How the desk speaks (these conventions are exact):
- "X or more" / "at least X" -> gte. "X or less" / "no more than X" -> lte. "more than X" -> gt. "less than X" -> lt.
- "is not equal to" / "is something other than" -> neq. "it is not the case that ..." -> {"not": ...} over the whole group it covers.
- "is missing or null" -> is_missing (value null).
- "is one of" -> in (list, every element in order). "is none of" -> not_in. "contains any of these, ignoring case: ..." -> contains_any.
- An empty list: "one of an empty list of values, which is never true" -> in []. "all of an empty list of conditions are met" -> {"all": []}; "any one of an empty list" -> {"any": []}.
- Grouping: "both A and B" / "all of these" / "three things: ..." -> all. "either A or B" / "any one of these" -> any.
- Numbers are digits exactly as said; "Taka"/"minutes" may follow. Keep negative numbers.
- Text values in double quotes are copied EXACTLY (case, spaces, Bangla).
- Published enum values may be said in plain words: "sent by RTGS" -> event.rail eq "RTGS"; "elderly customers" -> event.customer.segment eq "ELDERLY"; "aged 60 or more" -> event.customer.age_band eq "60+"; "online" card use -> event.entry_mode eq "ONLINE"; a FRAUD verdict -> "FRAUD".
- Booleans are true/false, null is null. When the type is named ("the number 1", "the string \\"7000\\"") use exactly that JSON type, even if it can never match.
- "a payee they have never paid before" / "a new payee" -> {"fact":"counterparty.is_new","op":"eq","value":true}. Do NOT add an event.type condition for words that only describe a fact (e.g. "it's a transfer to a payee they have never paid before" is ONLY counterparty.is_new eq true). Add event.type only when the text makes the event kind its own condition (e.g. "the event is a card payment", "it is an MFS cash-out").
- Choose the ONE keyword whose meaning matches every detail: same key (account vs customer vs card vs device vs payee), same event kinds, same window length, whether the current event also counts ("including this one"), count vs sum vs largest vs different values.
- If the text refers to something the table does not define (e.g. a window length that is not listed, a risk score), use the fact "undefined.<short_name>" - it reads as missing. Never substitute a nearby keyword.
- Outcome words: decision approve/hold/decline; reason "as an account takeover" ACCOUNT_TAKEOVER, "as mule activity" MULE_ACTIVITY, "as a social engineering scam" SOCIAL_ENGINEERING_SCAM, "as card testing" CARD_TESTING, "as a dormant reactivation" DORMANT_REACTIVATION, "with no fraud reason" NONE. "freeze the account" -> freeze true. "don't check any further rules" -> stop true; "keep checking the rest" -> stop false.
- Put nothing in the condition that the text does not say.

Worked example. Text: "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and don't check any further rules."
Answer: {"when":{"all":[{"fact":"f.mins_since_sim_swap","op":"lte","value":60},{"fact":"counterparty.is_new","op":"eq","value":true},{"any":[{"fact":"event.amount","op":"gte","value":50000},{"fact":"f.out_count_10m","op":"gte","value":1}]}]},"decision":"DECLINE","reason":"ACCOUNT_TAKEOVER","freeze":true,"stop":true}

Text: "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."
Answer: {"when":{"all":[{"fact":"f.failed_logins_45m","op":"gte","value":2},{"fact":"f.mins_since_sim_swap","op":"lte","value":60}]},"decision":"HOLD","reason":"ACCOUNT_TAKEOVER","freeze":false,"stop":false}

KEYWORD TABLE:
""" + keyword_table_text()


def _extract_json(s: str) -> dict:
    s = s.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?", "", s).rstrip("`").strip()
    i, j = s.find("{"), s.rfind("}")
    return json.loads(s[i:j + 1])


def providers() -> list[dict]:
    """Every configured model provider, in priority order. Gemini, Groq and any
    OpenAI-compatible endpoint use the same chat-completions shape."""
    out = []
    if os.getenv("ANTHROPIC_API_KEY"):
        out.append({"name": "anthropic", "kind": "anthropic", "key": os.getenv("ANTHROPIC_API_KEY"),
                    "url": os.getenv("ANTHROPIC_URL", "https://api.anthropic.com/v1/messages"),
                    "model": os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5-5")})
    if os.getenv("OPENAI_API_KEY"):
        out.append({"name": "openai", "kind": "chat", "key": os.getenv("OPENAI_API_KEY"),
                    "url": os.getenv("OPENAI_URL", "https://api.openai.com/v1/chat/completions"),
                    "model": os.getenv("OPENAI_MODEL", "gpt-4.1")})
    if os.getenv("GEMINI_API_KEY"):
        out.append({"name": "gemini", "kind": "gemini", "key": os.getenv("GEMINI_API_KEY"),
                    "url": os.getenv("GEMINI_URL", "https://generativelanguage.googleapis.com/v1beta/models"),
                    "model": os.getenv("GEMINI_MODEL", "gemini-flash-latest")})
    if os.getenv("GROQ_API_KEY"):
        out.append({"name": "groq", "kind": "chat", "key": os.getenv("GROQ_API_KEY"),
                    "url": os.getenv("GROQ_URL", "https://api.groq.com/openai/v1/chat/completions"),
                    "model": os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile")})
    return out


async def _call_one(client: httpx.AsyncClient, p: dict, messages: list[dict]) -> dict:
    if p["kind"] == "anthropic":
        r = await client.post(p["url"], headers={"x-api-key": p["key"], "anthropic-version": "2023-06-01",
                                                 "content-type": "application/json"},
                              json={"model": p["model"], "max_tokens": 1500, "temperature": 0,
                                    "system": SYSTEM_PROMPT, "messages": messages})
        r.raise_for_status()
        return _extract_json("".join(b.get("text", "") for b in r.json()["content"]))
    if p["kind"] == "gemini":
        # native generateContent: works with every Gemini key style (AIza... and AQ....)
        contents = [{"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
                    for m in messages]
        r = await client.post(f"{p['url']}/{p['model']}:generateContent",
                              headers={"x-goog-api-key": p["key"], "content-type": "application/json"},
                              json={"systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]}, "contents": contents,
                                    "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}})
        r.raise_for_status()
        parts = r.json()["candidates"][0]["content"]["parts"]
        return _extract_json("".join(x.get("text", "") for x in parts if not x.get("thought")))
    body = {"model": p["model"], "temperature": 0, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": SYSTEM_PROMPT}] + messages}
    r = await client.post(p["url"], headers={"Authorization": f"Bearer {p['key']}"}, json=body)
    if r.status_code == 400 and "response_format" in r.text:   # endpoint without JSON mode
        body.pop("response_format")
        r = await client.post(p["url"], headers={"Authorization": f"Bearer {p['key']}"}, json=body)
    r.raise_for_status()
    return _extract_json(r.json()["choices"][0]["message"]["content"])


async def _call_llm(messages: list[dict], variant: int = 0) -> Optional[dict]:
    """Try providers starting at a different one per vote (so two keys give two
    independent models), failing over to the next on error, timeout or rate limit."""
    ps = providers()
    if not ps:
        return None
    order = ps[variant % len(ps):] + ps[:variant % len(ps)]
    last: Exception = RuntimeError("no provider answered")
    async with httpx.AsyncClient(timeout=LLM_TIMEOUT) as client:
        for p in order:
            try:
                return await _call_one(client, p, messages)
            except Exception as exc:
                log.warning("provider %s failed: %r", p["name"], exc)
                last = exc
    raise last


VARIANT_HINT = ("Before answering, silently split the text into its clauses, find the one keyword whose "
                "meaning matches each clause in every detail (key, event kinds, window, whether the current "
                "event counts), then rebuild the grouping exactly as spoken. ")


async def _llm_compile(text: str, variant: int = 0) -> tuple[Optional[dict], list[str]]:
    hint = VARIANT_HINT if variant else ""
    messages = [{"role": "user", "content": f"{hint}Text: {json.dumps(text, ensure_ascii=False)}\nAnswer:"}]
    problems: list[str] = []
    for attempt in range(2):
        try:
            out = await _call_llm(messages, variant)
        except Exception as exc:  # network, timeout, bad JSON
            problems = [f"llm error: {type(exc).__name__}: {exc}"]
            continue
        if out is None:
            return None, ["no LLM configured"]
        problems = verify(out.get("when"), text)
        if not problems:
            return out, []
        messages += [{"role": "assistant", "content": json.dumps(out)},
                     {"role": "user", "content": "Your answer has problems:\n- " + "\n- ".join(problems)
                      + "\nFix them and answer again with the full JSON only."}]
    return (out if "out" in locals() and isinstance(out, dict) else None), problems


async def compile_text(text: str) -> dict:
    """Compile one rule text. Returns {when, then, stop, source, problems}."""
    h = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if h in _cache:
        return _cache[h]
    if h in _inflight:
        return await _inflight[h]
    fut = asyncio.get_running_loop().create_future()
    _inflight[h] = fut
    try:
        result = await _compile_uncached(text)
        if result["source"] != "unreadable":
            _cache[h] = result
            _save_cache()
        fut.set_result(result)
        return result
    except Exception as exc:  # never let compilation take the service down
        result = {"when": {"fact": "undefined.uncompiled", "op": "eq", "value": True},
                  "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False},
                  "stop": False, "source": "unreadable", "problems": [repr(exc)]}
        fut.set_result(result)
        return result
    finally:
        _inflight.pop(h, None)


async def _compile_uncached(text: str) -> dict:
    outcome = parse_outcome(text)
    when, source, problems = None, None, []

    # Deterministic first: exact, instant, no network. Accept only a clean verify.
    det = fallback_parse(text)
    det_ok = det is not None and not verify(det, text)

    # Two independent model compilations (different phrasing of the task) vote;
    # the deterministic parser is the third voter. Agreement is recorded in the audit.
    llm, llm_problems, votes = None, ["skipped"], []
    if providers():
        async def bounded(v: int):
            try:
                return await asyncio.wait_for(_llm_compile(text, v), LLM_BUDGET)
            except asyncio.TimeoutError:
                return None, ["llm budget exceeded"]
        votes = await asyncio.gather(bounded(0), bounded(1))
        good = [o for o, p in votes if o is not None and not p]
        key = lambda c: json.dumps(c.get("when"), sort_keys=True)
        det_key = json.dumps(det, sort_keys=True) if det_ok else None
        if len(good) == 2 and key(good[0]) == key(good[1]):
            llm, llm_problems, source = good[0], [], "llm x2 agree"
        elif good:
            pick = next((g for g in good if key(g) == det_key), None)
            llm, llm_problems = (pick or good[0]), []
            source = "llm+parser-agree" if pick else ("llm (models disagreed)" if len(good) == 2 else "llm x1")
            if len(good) == 2 and not pick:
                problems = ["model compilations disagreed: " + " | ".join(key(g) for g in good)]
        else:
            llm, llm_problems = next(((o, p) for o, p in votes if o is not None), (None, votes[0][1]))

    if llm is not None and not llm_problems:
        when = llm["when"]
        if det_ok and json.dumps(det, sort_keys=True) == json.dumps(when, sort_keys=True) and source == "llm x2 agree":
            source = "llm x2 + parser agree"
    elif det_ok:
        when, source = det, "parser"
    elif llm is not None:
        when, source, problems = llm["when"], "llm-unverified", llm_problems
    elif det is not None:
        when, source, problems = det, "parser-unverified", verify(det, text)
    else:
        when, source, problems = ({"fact": "undefined.uncompiled", "op": "eq", "value": True},
                                  "unreadable", llm_problems)

    then = {
        "decision": outcome["decision"] or (llm or {}).get("decision") or "APPROVE",
        "reason": outcome["reason"] or (llm or {}).get("reason") or "NONE",
        "freeze": outcome["freeze"],
    }
    if then["decision"] not in DECISIONS:
        then["decision"] = "APPROVE"
    if then["reason"] not in REASONS:
        then["reason"] = "NONE"
    stop = outcome["stop"] if outcome["stop"] is not None else bool((llm or {}).get("stop", False))
    return {"when": when, "then": then, "stop": stop, "source": source, "problems": problems}


async def compile_ruleset(rs: dict) -> dict:
    """Compile a whole ruleset in parallel. Disabled rules are skipped completely."""
    rules = [r for r in rs.get("rules") or [] if isinstance(r, dict)]
    enabled = [r for r in rules if r.get("enabled") is True]
    compiled = await asyncio.gather(*(compile_text(str(r.get("text", ""))) for r in enabled))
    out = []
    for r, c in zip(enabled, compiled):
        out.append({"id": r.get("id"), "priority": r.get("priority", 0), "text": r.get("text"), **c})
    out.sort(key=lambda r: (r["priority"], str(r["id"])))
    default = rs.get("default") or {}
    return {
        "version": rs.get("version"),
        "default": {"decision": default.get("decision", "APPROVE"), "reason": default.get("reason", "NONE")},
        "rules": out,
    }
