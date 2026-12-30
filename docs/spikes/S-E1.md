# Spike S-E1: embed and rerank through Kong

Date: 2026-12-30. Ticket: E2-T2.

## Row: embedding query

Threshold: p95 <= 350 ms; p50 and p95 recorded

Result: UNVERIFIED (stub, no OpenAI key)

Verdict: FAIL (not measured)

Fallback: retrieval falls back to full-text search with OR words (not started, D5)

## Row: rerank 15 latency

Threshold: p95 < 700 ms; p50 and p95 recorded

Result: UNVERIFIED (stub, no OpenAI key)

Verdict: FAIL (not measured)

Fallback: record and report to the boss (not started, D5)

## Row: rerank 30 latency

Threshold: p95 < 700 ms; p50 and p95 recorded

Result: UNVERIFIED (stub, no OpenAI key)

Verdict: FAIL (not measured)

Fallback: record and report to the boss (not started, D5)

## Row: rerank 15 failures

Threshold: <= 0.3% of at least 1,000 calls

Result: UNVERIFIED (stub, no OpenAI key)

Verdict: FAIL (not measured)

Fallback: run again with `--hedge-ms 700`; if that also fails, tell Keshav the full-answer rate that can be reached. Never switch the gate off (not started, D5)

## Row: rerank 30 failures

Threshold: <= 0.3% of at least 1,000 calls

Result: UNVERIFIED (stub, no OpenAI key)

Verdict: FAIL (not measured)

Fallback: run again with `--hedge-ms 700`; if that also fails, tell Keshav the full-answer rate that can be reached. Never switch the gate off (not started, D5)

## Record only

### vector length

Result: UNVERIFIED (stub, no OpenAI key)

### unknown ids

Result: UNVERIFIED (stub, no OpenAI key)

### score range per id (15)

Result: UNVERIFIED (stub, no OpenAI key)

### score range per id (30)

Result: UNVERIFIED (stub, no OpenAI key)

### identical top-6 share (15)

Result: UNVERIFIED (stub, no OpenAI key)

### identical top-6 share (30)

Result: UNVERIFIED (stub, no OpenAI key)

## Fallback

No fallback started: nothing was measured (D5). On a live FAIL:

- embedding query: retrieval falls back to full-text search with OR words
- rerank 15 latency: record and report to the boss
- rerank 30 latency: record and report to the boss
- rerank 15 failures: run again with `--hedge-ms 700`; if that also fails, tell Keshav the full-answer rate that can be reached. Never switch the gate off
- rerank 30 failures: run again with `--hedge-ms 700`; if that also fails, tell Keshav the full-answer rate that can be reached. Never switch the gate off

## Command and sample

`poetry run python scripts/spikes/s_e1.py --out ../docs/spikes/S-E1.md`

Run from `backend/`. Sample: 1 rerank warm-up, 1 embedding warm-up, 20 embedding calls and 1000 rerank calls at 15 and at 30 candidates.

## Notes

- The schema name `rerank_scores`, the wrapper `{scores: [{id, score}]}` and `max_completion_tokens` 1000 are ASSUMPTION. E2-T9's body has no output cap.
- A hedge run can cost twice as much: add `--hedge-ms 700 --budget-usd 8`.
- With `--live` the calls are paced below 80% of the tier's tokens per minute, capped at 1,000,000 (ASSUMPTION).
- Score stability uses the first `--n` valid replies of the failure run; the input is the same in every call.
- The spike Kong asks for no `apikey`, and all four routes drop it before the upstream.
- Live run: `OPENAI_API_KEY=... bash scripts/spikes/s_k1/up.sh live`, then `env -u KONG_LLM_API_KEY poetry run python scripts/spikes/s_e1.py --live --out ../docs/spikes/S-E1.md`, then `bash scripts/spikes/s_k1/up.sh down`: until then any local process can spend the key.

Addendum S-E1 (2026-12-30): for ADR-056, not measured (stub, no OpenAI key). The arch defaults stand and the live run is open.
