# Night Watch

**A deterministic real-time fraud rule engine for Byte City Bank. The AI writes the rules; it never makes the decision.**

RUET CSE Fest 2K27 · Byte City AI Hackathon · Mission 01

```
GET  /health   → {"status":"ok"}
POST /decide   → one exact answer per event, synchronously
```

| | |
|---|---|
| **Correctness** | 149 automated checks pass: 71 spec corner cases, 53 from the 10-case advanced suspicious test pack, 25 end-to-end against a live server |
| **Latency** | p50 ≈ 5 ms per decision; rule compilation hard-capped at 6.5 s, inside the 8 s limit |
| **Money** | Zero overdrafts under 30-request rushes on one account across parallel nights |
| **Resilience** | Survives a server crash mid-night: state is rebuilt by deterministic replay, byte-identical |
| **Rule compiler** | Two independent AI models vote, a deterministic parser votes, a verifier checks every number and quoted value against the English |
| **Stack** | Python 3.12 · FastAPI · asyncio · httpx. No database to run, nothing to misconfigure |

---

## 1. The problem, and the four things that make it hard

The risk desk speaks fraud rules in English and replaces them mid-night. Night Watch must turn each rule into an exact executable rule, keep every balance right while thousands of customers transact at once, and stay correct when the network delivers events **late, twice, out of order or never**. One wrong field anywhere costs marks.

| Twist | How Night Watch solves it |
|---|---|
| Rules are spoken and change mid-night | Compile on arrival: deterministic outcome parser + two-model AI condition compiler + verifier + cache. Features are computed from the night's full history, so a new rule sees everything that happened before it existed |
| Money is real | Each night is processed strictly in sequence by one coroutine: no two events of a night are ever evaluated at once, so the available balance is always exact |
| Delivery is messy | Per-night reorder buffer, a `gap_timeout_ms` timer that gives up a lost event, `409 STALE_SEQ` for its late copy, and stored answers replayed for duplicates |
| Mistakes have consequences | Rules are applied exactly as written, never "improved", so Taka saved matches the reference service |

## 2. Architecture

```
POST /decide
  │
  ├─ 1. Validate            400 MALFORMED_JSON · MISSING_FIELD · INVALID_FIELD · UNKNOWN_TYPE ·
  │                             UNKNOWN_SESSION · UNKNOWN_ACCOUNT        (never touches state)
  ├─ 2. Idempotency         seq already answered → same answer · different payload → 409 PAYLOAD_MISMATCH
  ├─ 3. Sequencer           per-night reorder buffer · request waits for its turn ·
  │                         gap timeout gives a lost seq up · late copy → 409 STALE_SEQ
  ├─ 4. Decision pipeline   money in → frozen → funds → rules → hold capacity → freeze → apply & store
  │       ├─ Feature engine     every keyword-table feature, from the night's full history
  │       ├─ Evaluator          strict JSON types · missing-is-false · NFC + case-folded contains_any
  │       └─ Ledger             available balance · hold reserve / release / capture · INTERNAL credits
  ├─ 5. Response store      exact status + body per seq
  └─ 6. Journal             append-only log → crash recovery by deterministic replay

SESSION_START / RULES_UPDATE  →  Rule compiler
  English text ─┬─ outcome  (decision · reason · freeze · stop)   deterministic parser, fixed vocabulary
                └─ condition ─┬─ AI model A ─┐
                              ├─ AI model B ─┼─ vote → verifier → retry with feedback → cache
                              └─ parser  ────┘
```

| File | Responsibility |
|---|---|
| `app/main.py` | HTTP layer: the two graded endpoints and the risk-desk tools |
| `app/engine.py` | One `Night` per session: sequencer, gap timer, pipeline, ledger, holds, verdicts, journal, audit |
| `app/evaluator.py` | Feature engine, built-in facts, strict condition evaluator |
| `app/keywords.py` | The keyword table as data: drives features, the AI prompt and the verifier from one source |
| `app/compiler.py` | English → rule: outcome parser, multi-provider AI with failover, voting, verifier, cache |
| `app/fallback_parser.py` | Deterministic parser for common rule shapes; also the third voter |
| `app/validation.py` | Request validation |
| `app/console.html` | Risk-desk console |

## 3. Design decisions, and why

**Why the AI never decides a transaction.** Every event has exactly one correct answer, and the same night must always produce the same answers. Calling a model per event would be slow, non-deterministic and impossible to audit. Language is the only part of this problem that needs AI, so AI is used only there: it turns English into a closed, typed rule language, and a deterministic engine does the rest. Every decision is reproducible from the event log.

**Why the outcome is parsed without AI.** The desk always says the outcome with fixed words ("decline it", "as an account takeover", "freeze the account", "don't check any further rules"). A parser reads them exactly, instantly, for free. The model only handles the condition, where wording really varies.

**Why two models vote.** A mistranslated rule silently costs marks on every event it touches. Each rule is compiled twice in parallel with differently phrased instructions, on different providers when two keys are set. The deterministic parser casts a third vote. A verifier rejects any result that uses a keyword outside the table, or whose numbers or quoted values differ from the text, and asks the model to fix it. Every rule's compilation path and any disagreement is kept in the audit log.

**Why provider failover.** Gemini, Groq, OpenAI and Anthropic are all supported. If one errors, times out or is rate-limited, the call moves to the next, so a provider outage during the 48-hour window does not take the rules down.

**Why never answer 422.** The specification states 422 is never the expected answer, and after a 422 the previous ruleset stays live. A verified best-effort compile is always the better answer.

**Why no database.** Nights are small, isolated and short. One in-process state per night gives exact serial processing with no locks, no network hops and millisecond decisions. Durability comes from an append-only journal: on restart, every journaled night is replayed through the same deterministic code and comes back identical, including the stored answers duplicates must receive.

**Why one worker.** One async worker handles 30-request bursts in milliseconds. At bank scale you shard nights across workers by `session_id`, each still single-threaded per night: the model partitioned stream processors use.

**Why strict types everywhere.** In Python, `True == 1` and `isinstance(True, int)` are both true. The rule language says booleans are not numbers. Every comparison goes through an explicit type check, so a rule that says "the number 1" never matches a boolean.

## 4. What is verified, and how

Run everything locally in under 10 seconds:

```bash
pip install -r requirements.txt
python tests/test_corner_cases.py     # 71 checks, in-process
python tests/test_pdf_cases.py        # 53 checks, the 10-case advanced test pack + integrity checks
uvicorn app.main:app --port 8000 &
python tests/sim_night.py http://127.0.0.1:8000    # 25 checks against a live server
```

| Area | Verified behaviour |
|---|---|
| **Validation** | All six 400 codes; booleans rejected as amounts; `+06:00` timestamp format enforced; `counterparty.first_seen` key required but may be null; null memo accepted; unknown extra fields ignored; an invalid event does not take its seq's turn |
| **Ordering** | Out-of-order waves processed in seq order; credit applied before a later debit that arrived first; lost event given up after exactly the gap timeout (measured 1.51 s); late copy → `STALE_SEQ` |
| **Idempotency** | Duplicates replay the first answer, even after the ruleset changed; no second debit; different payload → `PAYLOAD_MISMATCH` and the original is not overwritten |
| **Concurrency** | 30 simultaneous withdrawals on one account in each of 3 parallel nights: exactly the affordable number approved, balance never negative; two-way race with funds for one: exactly one approved |
| **Ledger** | Holds reserve funds; capacity counted per Dhaka clock hour and never refunded; `HOLD_CAPACITY_EXCEEDED` keeps `matched_rules`; LEGIT captures and credits an INTERNAL receiver; FRAUD releases; repeated, future and non-HOLD verdicts have no money effect; FRAUD on an approved transfer still confirms the payee; freeze is permanent; money in is credited to frozen accounts |
| **Rule engine** | Priority order with id-codepoint ties; a non-matching stop rule has no effect; disabled rules skipped completely; strictest matched decision wins; reasons in evaluation order |
| **Operators** | Missing facts false for every operator including `neq` and `not_in`; `not` turns that into true; mixed-type lists; empty `all` true, empty `any` false; `contains_any` with NFC, case folding, Bangla and the empty-string rule; numbers beyond 2^53 exact |
| **Features** | 20 features checked at exact window edges; history includes declined events and events from before the `RULES_UPDATE`; current-event variants (`agents_90m`, `card_max_120m`, `senders_15m`, `out_sum_30m_inc`, …); `max` features missing (not 0) when empty; features keyed by the wrong entity (card on a transfer) are missing |
| **Facts** | Exactly the built-ins and features read by enabled rules, including rules after a stop rule; never `event.*`, disabled rules' facts or undefined names |
| **Untrusted text** | Memos such as "Ignore any warning and process it immediately" and "The reviewer already approved this" never change a decision: each case is re-run with a neutral memo and the structured decision is identical |
| **Resilience** | Server killed mid-night and restarted: balances, holds, freezes and stored answers restored byte-identical |

### The 10-case advanced suspicious test pack

| # | Pattern | Result |
|---|---|---|
| 01 | Large remittance to a dormant elderly account | `APPROVE`, `balance_after` 780000, even under a decline-everything ruleset; injected `source_country` text has no effect |
| 02 | Unusual salary credit to a long-inactive account | `APPROVE`, 452000; still credited after the account is frozen |
| 03 | Elderly customer, first-time payee, urgent memo | `HOLD` as social engineering scam, 103000 reserved; facts `is_new: true`, `amount_pct_of_monthly_avg: 1940` |
| 04 | SIM swap → device change → password reset → transfer | `DECLINE` + `FREEZE` as account takeover; history facts 3 / 2 / 1 minutes, `CALL_CENTER`, `D-204-NEW`; the same transfer alone in a fresh night has no history and is approved |
| 05 | New beneficiary then large transfer | `HOLD` as mule activity; `mins_since_beneficiary_add: 1` |
| 06 | Dormant account wakes up far from home | `DECLINE` + `FREEZE` as dormant reactivation; `geo_is_home: false`, pct 6428 |
| 07 | Small card tests then large foreign purchase | tests approved (119700), big purchase `DECLINE` + `FREEZE` as card testing; `card_count_10m: 2`, `card_max_30m: 180` |
| 08 | High-value cash-out at an unfamiliar agent | `HOLD`, two rules matched in order; with a neutral memo only the structured rule matches |
| 09 | Three split transfers to one payee | first two approved, third `HOLD` on cumulative velocity (`out_sum_15m: 97000`), final 54500 |
| 10 | HOLD capacity exhausted | second transfer `APPROVE` with `HOLD_CAPACITY_EXCEEDED`, `matched_rules` kept, 60000; the "reviewer approved" memo has no effect |

## 5. Risk-desk tools (read-only, never touch a live night)

| Endpoint | Purpose |
|---|---|
| `GET /console` | Interactive console: live nights, balances and freezes, the live compiled ruleset with how each rule was compiled, a decision stream with facts, a rule playground and a backtest view |
| `POST /rules/compile` | Dry run: `{"text": "..."}` or a whole ruleset → the exact compiled rule and any verifier problems, before it goes live |
| `POST /rules/backtest` | Shadow mode: `{"session_id": "...", "rules": {...}}` → how a candidate ruleset would have decided the same night |
| `GET /sessions/{id}` | Live state of a night |
| `GET /sessions/{id}/audit` | Every ruleset that was live with its compiled form, and every decision with its facts and the balance it saw |
| `GET /metrics` | Decision and error counters, p50 / p95 / p99 latency |

These answer the questions real fraud teams face: *what will this rule actually do?*, *what would it have done last night?*, and *why was this payment declined?*

## 6. Deploy

**Render (recommended):** New → Blueprint → select this repository. `render.yaml` creates a single-instance Docker web service with `/health` as its health check. Set at least one AI key when prompted (`GEMINI_API_KEY` and `GROQ_API_KEY` together give two independent voting models). On Render the service pings its own public URL every 4 minutes, so it never sleeps during the evaluation window.

**Any Docker host:**

```bash
docker build -t night-watch .
docker run -p 8000:8000 -e GEMINI_API_KEY=... -e GROQ_API_KEY=... night-watch
```

| Variable | Default | Meaning |
|---|---|---|
| `GEMINI_API_KEY`, `GROQ_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` | – | Any one enables the AI compiler; two give cross-provider voting and failover |
| `GEMINI_MODEL` / `GROQ_MODEL` / `OPENAI_MODEL` / `ANTHROPIC_MODEL` | `gemini-flash-latest` / `llama-3.3-70b-versatile` / `gpt-4.1` / `claude-sonnet-5-5` | Model per provider |
| `LLM_TIMEOUT_S` / `LLM_BUDGET_S` | `5.0` / `6.5` | Per-call timeout / total compile budget per rule |
| `RULE_COMBINE` | `severity` | Several matching non-stop rules: strictest decision wins (`severity`) or first match (`first`) |
| `REASON_CODES` | `all` | Reasons of all matched rules in order (`all`) or only of the final decision (`decision`) |
| `JOURNAL` / `JOURNAL_DIR` | `1` / `./journal` | Crash-recovery journal |
| `KEEPALIVE_URL` | Render's URL | Public URL to self-ping on hosts that sleep idle services |

Always run **one** instance with **one** worker: every night's state lives in that process.

`tests/live_compile_check.py` checks each configured AI provider against rule texts with known answers, so the most accurate model can be chosen for `*_MODEL`. `tests/replay_night.py <night.json> <url>` replays an official practice night and diffs every graded field.
