# Evaluator Audit: Night Watch

An honest review against the problem statement, as a strict evaluator would do it.

## 1. Does it meet the MVP the statement asks for?

| Statement requirement | Status | Evidence |
|---|---|---|
| `GET /health` → `{"status":"ok"}` | Done | `app/main.py` |
| `POST /decide` for every event type, synchronous | Done | all 15 types handled |
| Per-session state, nights isolated, several at once | Done | `t_concurrency`: 3 nights × 30-request rush in parallel |
| Put each night back in order; gap timeout; never wait forever | Done | `t_sequencing`, `sim_night` (1.51 s gap) |
| Duplicates replay the first answer, even after a rule change | Done | `t_sequencing` |
| `PAYLOAD_MISMATCH`, `STALE_SEQ` | Done | `t_sequencing` |
| Six 400 codes; an invalid event does not take its seq | Done | `t_sequencing`, `sim_night` |
| 422 only on uncompilable rulesets | Never returned on purpose (it is never the expected answer) | `compiler.py` |
| Spoken rules compiled on the spot, replaced mid-night | Done | LLM ×2 vote + parser + verifier + cache |
| A new rule's feature sees history from before the update | Done | `t_features` (RULES_UPDATE at seq 9, features count seq 2–8) |
| Pipeline order (money-in, frozen, funds, rules, capacity, freeze, apply) | Done | `t_ledger` |
| Holds, hourly capacity by Dhaka clock, verdicts, INTERNAL credit timing | Done | `t_ledger` |
| `confirmed_fraud` after a FRAUD verdict on any transfer | Done | `t_ledger` |
| Strict types, missing-is-false incl. `neq`/`not_in`, NFC `contains_any` | Done | `t_operators` |
| Priority, id-codepoint ties, stop semantics | Done | `t_priority_stop` |
| `facts`: every built-in/feature read by enabled rules, nothing else | Done | `t_operators`, `t_priority_stop`, `t_features` |
| All 48 keyword-table features, window edges inclusive | Done | `t_features` checks 20 of them at exact edges |
| Numbers beyond 32 / 53 bits | Done | `t_sequencing` (2^53+1, 2^60) |
| Answer within 8 s, including compilation | Done | compile budget 6.5 s; p50 ≈ 5 ms |
| Explanation on every money event | Done | generated from matched rules + facts |

**Test totals:** 71 adversarial in-process checks + 25 end-to-end checks against a live server + crash/restart replay. All pass.

## 2. What is NOT proven yet (be honest about these)

1. **Night 0 has not been replayed.** The file was not on this machine. `tests/replay_night.py` is ready.
2. **How several matching non-stop rules combine** is not stated in the two PDFs. Implemented: the strictest decision wins, reasons of all matched rules in order. Switchable with `RULE_COMBINE` / `REASON_CODES` without a code change. Night 0 will settle it.
3. **The LLM compiler has only been tested with a fake model.** It needs a real API key on the host. Without one, only the deterministic parser runs, and it only handles simple rule shapes.
4. **Duplicates with a different `received_at`** are treated as the same payload (the spec says `received_at` is network metadata no rule uses). Night 0 will confirm.

## 3. Is it top 1%?

The ranking is total score first, so "top 1%" means **near-perfect correctness on hidden nights**. Nothing else counts until that is true.

What most teams (including teams using ChatGPT, Grok, Claude or Copilot) will get wrong, and this build gets right:

- Python's `True == 1` breaking strict typing.
- `neq` / `not_in` on a missing fact returning true (it must be false).
- Features that count the current event vs those that don't; window edges; `max` features being missing (not 0).
- Events declined at step 2/3 still being part of history.
- Facts of rules after a stop rule still being reported; disabled rules' facts not.
- A duplicate after a rule change replaying the *old* answer.
- Holds counted per Dhaka hour of the held event, never refunded.
- A FRAUD verdict confirming the payee even when the transfer was approved.
- Lost-event handling that never blocks past 8 s.
- Running multiple workers and splitting state (we pin one worker).

What would still separate first place from top 10:

| Lever | Status |
|---|---|
| Zero diffs on Night 0 | **Pending the file** |
| Real LLM key on the deployed host | **Pending you** |
| Always-on single instance, 48 h | **Pending deploy** |
| Compiler accuracy on unseen wording | Two-model vote + parser third voter + verifier + retry |
| Surviving a host restart mid-night | Journal + deterministic replay (proven) |
| Tie-break video | Console makes a strong 2-minute demo |

## 4. Judge questions ("why this, why not that")

**Why not let the LLM decide fraud directly?**
Every event has exactly one correct answer and the same night must always give the same answers. An LLM per event is slow, non-deterministic and unauditable. We use AI only where language is the problem, compiling English into a closed, typed rule language, and then a deterministic engine decides.

**What if the AI mistranslates a rule?**
Four guards: the outcome words are parsed without AI; two independent model compilations must agree; the deterministic parser votes too; a verifier rejects any AST whose numbers or quoted values differ from the text or that uses a keyword outside the table, and the model is asked to fix it. Every rule's compilation source and any disagreement is in the audit log, and `/rules/compile` lets the desk check a rule before it goes live.

**Why no database?**
Nights are small, isolated and short. A single in-memory process gives exact serial processing per night (no race conditions, no distributed locks) and millisecond latency. Durability comes from an append-only journal: on restart we replay it deterministically and recover every balance and stored answer.

**Why one worker? Doesn't that limit scale?**
For this workload one async worker handles bursts of 30 requests in milliseconds. In production you would shard nights (sessions) across workers by `session_id` hash, each still single-threaded per night. That is the same model Kafka-partitioned stream processors use.

**Why not return 422 when a rule can't be compiled?**
The spec says 422 is never the expected answer, and after a 422 the old ruleset stays live. A best-effort compile that is verified is strictly better than refusing.

**How do you handle a lost event?**
The request for the next event waits; after `gap_timeout_ms` (1500 ms) the missing seq is given up, the night moves on, and a late copy gets `409 STALE_SEQ`. Never more than one gap timeout per missing event, well inside 8 s.

**How do you prevent double-spending in a rush?**
Each night is processed strictly in seq order by one coroutine; no two events of the same night are ever evaluated at the same time, so the available balance is always exact. Tested with 30 concurrent cash-outs on one account in three parallel nights.

**Why a console if the frontend isn't judged?**
It isn't for the grader. It's for the risk desk (and for us): see what a rule compiles to before pushing it, replay a night under a candidate ruleset (shadow mode / backtest), and audit why each decision was made. That's the gap in real rule engines: analysts can't safely test rule changes.

**What's your biggest limitation?**
Compiler accuracy depends on the model for unusual wording. We mitigate with voting, verification and a deterministic fallback, and we log every disagreement so it can be reviewed.

**What would you build next?**
Rule read-back (render the compiled AST back to canonical English for the analyst to approve), per-rule hit-rate and false-positive tracking from analyst verdicts, and sharded multi-worker deployment.
