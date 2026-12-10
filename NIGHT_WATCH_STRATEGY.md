# Night Watch — Top-1% Strategy (RUET CSE Fest 2K27, Mission 01)

> **Reality check first.** Mission 01 is **not** judged on slides, business models or pitches.
> A machine plays hidden "nights" against your deployed `/decide` endpoint and compares every field of
> every response with the exact expected answer. **Score = correctness.** No PPT is submitted. The video
> only breaks ties. A frontend "is not required and is not judged".
>
> Everything in the generic template that is about PPT, market size, revenue models or research citations
> is worth **0 marks** tonight. Spend every minute until 22:00 on a correct, deployed, always-on service.

---

## 1. Problem in 3 sentences (Phase 1)

Byte City Bank needs a **real-time, deterministic fraud rule engine** behind one HTTP API. It must turn
risk-desk rules written in **spoken English** into exact executable rules (hot-swapped mid-night), keep a
**correct per-session ledger** (balances, holds, freezes) under concurrent bursts, and rebuild the true event
order from a **lossy, duplicated, out-of-order** stream. Every graded field must match the one correct answer.

### Hard requirements extracted (do not miss any)

| Area | Requirement |
|---|---|
| Endpoints | `GET /health` → 200 `{"status":"ok"}`; `POST /decide` for every event type |
| Latency | Every `/decide` answered in **< 8 s**, including requests you hold back and rule compilation |
| Uptime | Up for the full **48 h** window (10 Dec 22:00 → 12 Dec 22:00). No redeploys after 22:00 tonight |
| Isolation | All state keyed by `session_id`; nothing carries across nights; several nights run at once |
| Ordering | Process strictly in `seq` order 1…N; wait up to `gap_timeout_ms` (1500 ms) for a missing seq, then give its slot up |
| Late copy | A dropped seq arriving after its slot was given up → `409 STALE_SEQ` |
| Duplicates | Same seq + same payload → **byte-identical first answer** (even after rule changes, even if it was a 422). Different payload → `409 PAYLOAD_MISMATCH` |
| Validation | 400 codes: `MALFORMED_JSON`, `MISSING_FIELD`, `INVALID_FIELD`, `UNKNOWN_TYPE`, `UNKNOWN_SESSION`, `UNKNOWN_ACCOUNT`. Invalid events change nothing and do **not** take the seq's turn |
| 422 | Only for an uncompilable ruleset, and it is **never** the expected answer → effectively never return it |
| Pipeline | Money-in → Frozen → Funds → Rules → Hold capacity → Freeze → Apply & store (exact order) |
| Facts | Return every feature + built-in fact that any **enabled** rule of the live ruleset reads (not `event.*`) |

---

## 2. Where the 100 marks are (this is your priority order)

| Dimension | Marks | What actually wins it |
|---|---|---|
| Facts & features | **18** | Exact feature math: windows `[t−W, t]` inclusive, "current counts" vs not, distinct-by-type, missing vs 0 |
| Rule engine | **14** | Correct English→rule compilation + strict-typed operators + priority/stop semantics |
| Concurrency | 12 | One serialized processor per session — zero double-spends in 30-request rushes |
| Out-of-order | 12 | Reorder buffer + 1500 ms gap timer + `STALE_SEQ` |
| Consequences (Taka) | 12 | Comes free if rules are exact ("applying the official rules exactly scores 1") |
| Ledger | 10 | Available balance, hold reserve/release/capture, INTERNAL credits, freezes |
| Idempotency | 9 | Store the exact response per seq; replay it |
| Validation | 7 | Six 400 codes, correct status + code |
| Isolation | 6 | Per-session state, no globals |

**Key insight:** 60 % of the marks (concurrency, ordering, ledger, idempotency, validation, isolation, Taka)
are **pure deterministic engineering** that most teams will get partially wrong. The "AI" part (rule
compilation) feeds the other 32 %. A top-1 % team nails the boring 60 % *perfectly* and makes the compiler
self-verifying.

---

## 3. The winning architecture (Phases 3, 6)

```
Grader ──HTTPS──► FastAPI / Node (1 process, 1 worker, in-memory state)
                      │
                      ├─ 1. Parse + validate  (400s; never touches state)
                      ├─ 2. Idempotency gate  (seq seen? same payload → stored reply; else 409)
                      ├─ 3. Session sequencer (per-session reorder buffer + gap timer; request awaits its turn)
                      │        └─ processes seq k only when k-1 is done or given up
                      ├─ 4. Event processor   (single-threaded per session → no races)
                      │        ├─ RULES_UPDATE / SESSION_START → Rule Compiler
                      │        ├─ money event → Pipeline (§10.2) → Ledger
                      │        ├─ ANALYST_VERDICT → hold release/capture, confirmed_fraud payees
                      │        └─ append to History (all valid processed events, any decision)
                      ├─ 5. Feature engine    (pure functions over History, keyed by account/customer/card/device/payee)
                      └─ 6. Response store    (seq → exact status + body)

Rule Compiler (the "AI" part):
   English text ──► Outcome extractor (deterministic regex: decision / reason / freeze / stop)
                └─► Condition compiler (LLM, temperature 0, keyword table in prompt, JSON-schema output)
                       └─► Verifier (every number & every "quoted string" in the text appears in the AST;
                                     only legal keywords/ops; on failure → retry / second model)
                       └─► Cache by sha256(text)  (same text never re-compiled; deterministic replays)
```

**Why each piece (WHAT / WHY / HOW):**

- **Single process, in-memory dict per session** — the spec forbids nothing, nights are small and isolated,
  and a single event loop gives you serial per-session processing for free → concurrency marks with no DB,
  no locks across machines. Do **not** run multiple workers/replicas (state would split).
- **Python (FastAPI + asyncio)** recommended: arbitrary-size ints (numbers "may exceed 32 bits"), easy
  `unicodedata.normalize("NFC")`. Node is fine if that's your team's strength — but watch BigInt.
- **LLM only at compile time, never per event** — compile once per ruleset (a few seconds), then evaluation is
  microseconds and 100 % deterministic. This is the correct use of AI here.
- **Deterministic outcome extraction** — the outcome vocabulary is *fixed* by the spec (approve/hold/decline,
  "as an account takeover"…, "freeze the account", "don't check any further rules"/"keep checking the rest").
  A regex gets these 100 % right; don't let the LLM gamble on them.

---

## 4. The details that separate top 1 % from top 20 %

### 4.1 Ordering & idempotency
- Validate **before** sequencing; a 400 event is not stored and doesn't consume its seq.
- Per session keep `next_seq`, `pending: {seq: (event, future)}`, `responses: {seq: (status, body)}`, `given_up: set`.
- When `next_seq` is missing and something later is waiting, start a 1500 ms timer; on expiry mark `next_seq` given up, advance, drain.
- A request for seq `k > next_seq` **keeps its HTTP connection open** until it is processed (well within 8 s).
- Late copy of a given-up seq → `409 STALE_SEQ`. Seq < next_seq already answered → duplicate path.
- Duplicate arriving while the original is still pending → await the same future.
- Payload equality: compare canonical JSON (sorted keys). **Check Night 0** whether duplicates can differ in `received_at`; if so exclude it.
- SESSION_START is sent alone and awaited — it creates the session; any other event for an unknown session → `UNKNOWN_SESSION`.

### 4.2 Pipeline & ledger (Problem §10)
- `available = opening + credits − approved debits − open holds`.
- Steps 2/3 responses: `matched_rules: []`, `actions: []`, no rule evaluation, **but the event still goes into History**.
- Hold capacity is per **Dhaka clock hour of the held event's `ts`** (bucket by `YYYY-MM-DDTHH`), counts only final HOLDs, never refunded.
- `ANALYST_VERDICT`: only acts if stored decision was HOLD and still open. FRAUD → release; LEGIT → capture (+ credit receiver on INTERNAL).
- **FRAUD on a TRANSFER marks the payee `confirmed_fraud` regardless of what you decided.**
- Money-in credits even frozen accounts. Approved INTERNAL credits receiver immediately.
- `balance_after` = available balance of `account_id` after the event (also on DECLINE).

### 4.3 Rule evaluation
- Sort enabled rules by `(priority, id)` (codepoint order). Evaluate in order; `stop` only fires on a match.
- **Open question — verify on Night 0 before coding:** how decision/reason combine when several non-stop rules
  match (likely: `matched_rules` = all matches in order, `reason_codes` = their reasons in order, decision =
  most severe DECLINE > HOLD > APPROVE; no match → default decision + `[default.reason]`). Diff against the
  Night 0 expected bodies to confirm.
- Freeze action only if **final** decision is DECLINE and **any** matched DECLINE rule has freeze.

### 4.4 Operators — the Python traps that silently lose marks
- `True == 1` and `isinstance(True, int)` are **True in Python**. The spec says booleans are not numbers.
  Write a strict `same_type(a, b)` (bool vs int vs str) and use it in `eq/neq/in/not_in/gt…`.
- Missing / null / wrong type → leaf is **false for every op, including `neq` and `not_in`** (only `is_missing` is true).
- `contains_any`: NFC-normalize + lowercase both sides; non-string fact → false; `""` element matches any present string; empty list → false.
- Empty `all` → true, empty `any` → false.

### 4.5 Features (18 marks — the biggest bucket)
- History = every valid, non-duplicate, processed event of the night, **whatever its decision**, including
  non-money events and events declined at step 2/3. Lost/invalid/given-up events are not in it.
- Features see history from **before** the RULES_UPDATE that introduced them → always compute from full history, never incrementally per rule.
- Window = `ts ∈ [t−W, t]` inclusive. "Minutes since" = floor.
- Watch the "current event also counts" features: `f.agents_90m`, `f.card_max_120m`, `f.cp_senders_30m`,
  `f.out_sum_30m_inc`, `f.senders_15m`, `f.senders_to_cp_60m`. All others exclude it.
- `max` features are **missing** (null) when nothing qualifies; counts/sums are 0.
- Distinct counts: values of different types differ.
- Key missing on the current event → feature missing.
- A rule mentioning an undefined feature (e.g. a 45-minute outgoing count — `out_count_{N}` only has 10/15/20/25/30) → that leaf reads **missing**. Never compute it.
- `facts` = every `f.*` and built-in fact read by **any enabled rule** (even ones after a stop), computed for this event, `null` when missing. Only for events that reached step 4.

### 4.6 Compiler prompt essentials (LLM)
- System prompt = the full keyword table + conventions §1.7 + the Night 0 worked example + output JSON schema.
- Give the LLM the *condition part only* (or the full text but ignore its outcome) and require it to output
  `{"when": condition}` using only listed keywords, or a sentinel `"__undefined__"` fact for things the table
  doesn't define.
- Compile all rules of a ruleset **in parallel**, 5–6 s hard timeout, cache by text hash.
- Verifier: the multiset of digits-numbers and `"quoted strings"` in the text must equal those in the AST;
  type words ("the number 1", "the string \"7000\"") must produce the right JSON type.
- Fallback if the API fails: retry once with another model; never answer 422 (it's always wrong) — return ACK with best-effort rules.

---

## 5. MVP scope for the remaining time (Phase 5)

| Priority | Item | Marks it protects |
|---|---|---|
| **Must** | Deployed `/health` + `/decide` returning plain ACK for non-money events | everything |
| **Must** | Validation (400s), per-session state, idempotent stored replies | 22 |
| **Must** | Sequencer with gap timer + STALE_SEQ | 12 |
| **Must** | Pipeline + ledger + holds + verdicts + freeze | 22 |
| **Must** | Evaluator with strict operators + all features in the keyword table | 32 |
| **Must** | LLM compiler + deterministic outcome parser + cache | feeds 32 + 12 |
| Should | Night 0 replay harness (send deliveries incl. waves, diff every field) | catches bugs in all |
| Should | Keep-alive pinger so the host never sleeps during 48 h | uptime |
| Nice | Explanation string generated from matched rules + facts (required field, not scored) | tie-break video |
| **Skip** | Frontend, database, auth, dashboards, Docker polish, slides | 0 marks |

---

## 6. Hour-by-hour plan (today, 19:30 → 22:00 BST)

| Time | Task |
|---|---|
| 19:30–19:45 | Skeleton FastAPI app, `/health`, deploy to host **now** (Render/Railway/Fly/VPS). Get the public HTTPS URL. |
| 19:45–20:25 | Validation, session store, sequencer + gap timer, idempotency, ledger pipeline, verdicts |
| 20:25–21:05 | Feature engine (all keywords), strict evaluator, compiler (regex outcome + LLM condition + verifier + cache) |
| 21:05–21:30 | Night 0 replay harness; fix every diff. Also hand-craft 3–4 edge nights (dupes, drops, rush on one account) |
| 21:30–21:45 | Deploy final, hit the public URL with the harness, `git push`, **submit the form early** |
| 21:45–21:58 | Record 2–3 min explanation video (script below), upload, finalize submission |

Hosting notes: free tiers that sleep after inactivity can lose an in-flight night and cold-start past 8 s.
Use an always-on instance, or add an external pinger to `/health` every 5 minutes. Keep exactly **one** instance.
Put the LLM API key in the host's environment variables, never in the repo.

---

## 7. Risks & mitigation (Phase 8)

| Risk | Sev | Prob | Mitigation |
|---|---|---|---|
| LLM mistranslates a rule | High | Med | Deterministic outcome parse; number/string verifier; retry; cache; temperature 0 |
| LLM API down/slow during 48 h | High | Low–Med | 6 s timeout, second model fallback, cache; compile all rules in parallel |
| Host sleeps / restarts mid-night | High | Med | Always-on plan + pinger; single instance; nothing else depends on disk |
| Double-spend in rush | High | Med if multi-worker | One worker, per-session serial processing |
| Python bool==int bug | Med | High | Strict type check helper, unit tests |
| Off-by-one in windows / "current counts" | High | High | Table-driven feature defs mirroring the keyword table; Night 0 diff |
| Running out of time | High | High | Deploy skeleton first; submit form early; skip everything non-graded |

---

## 8. Evaluator simulation (Phase 13) — honest scores for this plan

| Area | Score | Reason |
|---|---|---|
| Problem understanding | 9 | Maps every graded dimension to a component |
| Innovation | 7 | Hybrid compiler (deterministic outcome + LLM condition + self-verification) is the smart part |
| Solution quality | 8 | Deterministic, auditable, replayable |
| Technical feasibility | 8 | Buildable in ~2.5 h only if the team skips all non-graded work |
| Prototype potential | 9 | The prototype *is* the product |
| Scalability | 7 | In-memory single node is right for the contest; production would need a durable log |
| Overall competitiveness | 8–9 | Only if Night 0 replays with zero diffs |

- **Biggest weakness:** dependence on an external LLM during the 48 h window. Answer: cache + verifier + fallback, and compilation happens only on ruleset changes.
- **Strongest advantage:** exactness on the 60 % "boring" dimensions most teams under-test.
- **Most likely judge question (finals):** "What if the AI compiles a rule wrong?" → "The LLM never decides a transaction. It only proposes an AST, which we verify against the text's numbers, quoted values and the closed keyword table; outcomes are parsed deterministically; every decision is reproducible from the event log."

---

## 9. Explanation video script (tie-breaker, ~2 min)

1. **0:00–0:15** "Night Watch: a deterministic real-time fraud rule engine where AI compiles the risk desk's spoken rules, but never makes the decision."
2. **0:15–0:45** Architecture diagram above: validate → idempotency → sequencer → pipeline → ledger → features → response store.
3. **0:45–1:20** Live: replay Night 0 with out-of-order wave + duplicates; show 100 % field matches.
4. **1:20–1:45** Show a RULES_UPDATE in English → compiled AST → verifier passing → new rule reading history from before the update.
5. **1:45–2:00** Rush test: 30 concurrent withdrawals on one account, zero overdraft. Close: "Exact, explainable, replayable."

## 10. Positioning for the onsite final (Phase 14, use on 1–2 Jan)

- **30-second pitch:** "Banks change fraud rules faster than engineers can redeploy. Night Watch lets the risk desk speak a rule in English and have it live in seconds, safely: an LLM compiles the rule into a closed, typed rule language, a verifier proves it matches the text, and a deterministic engine enforces it against a correct ledger, even when events arrive late, twice or out of order."
- **Killer differentiator:** *AI writes the rule, never the verdict.* Every decision is deterministic and replayable.
- **Recommendation:** **PURSUE**, modified: drop the PPT/business-model work for Mission 01 entirely and treat it as a correctness contest.
