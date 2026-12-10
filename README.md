# Night Watch

**A deterministic real-time fraud rule engine for Byte City Bank. AI compiles the risk desk's spoken rules; it never decides a transaction.**

RUET CSE Fest 2K27 · Byte City AI Hackathon · Mission 01.

| | |
|---|---|
| Graded API | `GET /health`, `POST /decide` |
| Stack | Python 3.12, FastAPI, asyncio, httpx (no database) |
| State | In memory, one isolated `Night` per `session_id`, one process |
| Rule compiler | Deterministic outcome parser + LLM condition compiler + verifier + cache + deterministic fallback |

## Why it is built this way

Real fraud engines (bank rule engines, card-network risk rules, AML transaction monitoring) all share the same production problems:

1. **Rule changes need an engineer.** Analysts know what to look for, but rules are code or a vendor DSL, so each change waits for a release. Night Watch takes the rule in plain English and has it live in seconds.
2. **Messy event streams.** Mobile networks deliver late, twice, out of order or not at all. Many engines either double-process retries or block forever on a missing event. Night Watch rebuilds the order itself, answers retries idempotently and gives up on a lost event after the configured gap.
3. **Race conditions on balances.** Thirty withdrawals on one account at the same moment must never overdraw it. Each night is processed strictly in sequence inside one event loop, so there is no double-spend.
4. **Black-box decisions.** Regulators and customers need to know *why*. Every decision carries the matched rules, the exact facts the rules read, and a plain-language explanation, and the whole night is replayable from its audit log.
5. **Untested rule changes.** A new rule can be compiled in dry-run and back-tested against a real night before it goes live.

## Architecture

```
POST /decide
   │
   ├─ 1 Validate          400 MALFORMED_JSON / MISSING_FIELD / INVALID_FIELD / UNKNOWN_TYPE /
   │                          UNKNOWN_SESSION / UNKNOWN_ACCOUNT  (never touches state)
   ├─ 2 Idempotency       seq already answered → same answer; different payload → 409 PAYLOAD_MISMATCH
   ├─ 3 Sequencer         per-night reorder buffer; a request waits for its turn;
   │                      gap_timeout_ms → seq given up; its late copy → 409 STALE_SEQ
   ├─ 4 Pipeline (§10.2)  money in → frozen → funds → rules → hold capacity → freeze → apply & store
   │      ├─ Feature engine   all keyword-table features, computed from the night's full history
   │      ├─ Evaluator        strict types (booleans are not numbers), missing-is-false, NFC contains_any
   │      └─ Ledger           available balance, hold reserve / release / capture, INTERNAL credits
   └─ 5 Response store    exact status + body per seq (replayed for duplicates)

RULES_UPDATE / SESSION_START
   └─ Compiler: outcome via fixed-vocabulary parser  +  condition via LLM (temperature 0, keyword table in prompt)
                → verifier (legal keywords/ops, numbers and quoted values match the text) → retry with feedback
                → cache by text hash (memory + disk)  → deterministic parser as fallback / second opinion
```

| File | Purpose |
|---|---|
| `app/main.py` | HTTP layer, the graded endpoints and the risk-desk tools |
| `app/engine.py` | `Night`: sequencer, gap timer, decision pipeline, ledger, holds, verdicts, audit |
| `app/evaluator.py` | Features, built-in facts and the strict condition evaluator |
| `app/keywords.py` | The keyword table as data (drives features, prompt and verifier) |
| `app/compiler.py` | English → rule AST (outcome parser, LLM, verifier, cache) |
| `app/fallback_parser.py` | Conservative deterministic parser for common rule shapes |
| `app/validation.py` | Request validation |
| `app/console.html` | The console page |
| `tests/sim_night.py` | End-to-end night against a running server: out-of-order, duplicates, lost event, rush, holds, freeze |
| `tests/test_corner_cases.py` | 71 adversarial checks, in-process, each tied to a line of the spec |
| `tests/replay_night.py` | Replays an official practice night file and diffs every graded field |

## Reliability features

- **Two-model voting compiler.** Each rule is compiled twice in parallel with differently phrased instructions; the deterministic parser is a third voter. Agreement, disagreement and verifier problems are stored in the audit log for every rule.
- **Crash-safe journal.** Every accepted event and every given-up seq is appended to a per-night journal. On restart, the service replays the journals; because processing is deterministic, every balance, hold, freeze and stored answer is reproduced exactly (duplicates after a restart still get their first answer).
- **Hard time budget.** Rule compilation is capped at 6.5 s so no request can pass the 8 s limit.

## Extra endpoints (read-only, never change a live night)

| Endpoint | What it is for |
|---|---|
| `GET /console` | Interactive risk-desk console: live nights, decision stream with facts, rule playground, backtest |
| `GET /sessions/{id}` | Live state of a night: balances, freezes, open holds, hold capacity, confirmed fraud payees |
| `GET /sessions/{id}/audit` | Every ruleset that was live (with its compiled AST and how it was compiled) and every decision with its facts |
| `POST /rules/compile` | Dry run: `{"text": "..."}` or a whole ruleset → the exact compiled rule plus verifier problems |
| `POST /rules/backtest` | Shadow mode: `{"session_id": "...", "rules": {...}}` → how a candidate ruleset would have decided the same night |
| `GET /metrics` | Decision counters, error codes, p50 / p95 / p99 latency |

## Run

```bash
pip install -r requirements.txt
uvicorn app.main:app --port 8000 --workers 1
python tests/sim_night.py http://127.0.0.1:8000
```

Environment:

| Variable | Default | Meaning |
|---|---|---|
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `GROQ_API_KEY` | – | Any one enables the LLM condition compiler (strongly recommended). Set two for two independent voting models and automatic failover on errors or rate limits |
| `ANTHROPIC_MODEL` / `OPENAI_MODEL` / `GEMINI_MODEL` / `GROQ_MODEL` | `claude-sonnet-5-5` / `gpt-4.1` / `gemini-flash-latest` / `llama-3.3-70b-versatile` | Model per provider |
| `LLM_TIMEOUT_S` | `6.0` | Per call; compilation must fit inside the 8 s request limit |
| `RULE_COMBINE` | `severity` | How several matching non-stop rules combine: `severity` (DECLINE > HOLD > APPROVE) or `first` |
| `REASON_CODES` | `all` | `all` matched rules' reasons in order, or only those of the `decision` |

**Run exactly one worker / one instance**: all night state lives in the process.

## Deploy

Docker: `docker build -t night-watch . && docker run -p 8000:8000 -e ANTHROPIC_API_KEY=... night-watch`.
Render: the included `render.yaml` deploys it as a Docker web service; set the API key in the dashboard.
Keep the instance always on for the 48-hour evaluation (or ping `/health` every 5 minutes).
