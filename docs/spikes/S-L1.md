# Spike S-L1: answer and degrade through Kong

Date: 2026-12-30. Ticket: E2-T2.

## Row: terra first content delta

Threshold: p50 <= 700 ms, p95 <= 1800 ms (UNCONFIRMED budget)

Result: UNVERIFIED (stub, no OpenAI key)

Verdict: FAIL (not measured)

Fallback: shorter quotes, or Keshav sets a new target (not started, D5)

## Row: first sentence after first delta

Threshold: p50 <= 350 ms, p95 <= 700 ms (to measure again)

Result: UNVERIFIED (stub, no OpenAI key)

Verdict: FAIL (not measured)

Fallback: shorter quotes, or Keshav sets a new target (not started, D5)

## Row: terra output rate

Threshold: p50 >= about 124 tok/s for 800 tokens (ESTIMATE)

Result: UNVERIFIED (stub, no OpenAI key)

Verdict: FAIL (not measured)

Fallback: cut output tokens (shorter quotes), or Keshav sets a new target (not started, D5)

## Row: terra full answer

Threshold: 0.5 s + full call p95 < 8 s

Result: UNVERIFIED (stub, no OpenAI key)

Verdict: FAIL (not measured)

Fallback: cut output tokens (shorter quotes), or Keshav sets a new target (not started, D5)

## Row: rate tier

Threshold: terra >= 410,000 and luna >= 550,000 tokens per minute (12.15, ESTIMATE)

Result: UNVERIFIED (stub, no OpenAI key)

Verdict: FAIL (not measured)

Fallback: a higher tier (Keshav buys credit) (not started, D5)

## Row: strict-schema streaming

Threshold: every output valid (ASSUMPTION)

Result: UNVERIFIED (stub, no OpenAI key)

Verdict: FAIL (not measured)

Fallback: TBD: stop and report to the boss (not started, D5)

## Record only

### terra schema-valid share

Result: UNVERIFIED (stub, no OpenAI key)

### terra output tokens

Result: UNVERIFIED (stub, no OpenAI key)

### terra cached prefix

Result: UNVERIFIED (stub, no OpenAI key)

### terra store: false accepted

Result: UNVERIFIED (stub, no OpenAI key)

### terra sufficient=false on the unanswerable question

Result: UNVERIFIED (stub, no OpenAI key)

### terra quote accuracy

Result: UNVERIFIED (stub, no OpenAI key)

### luna schema-valid share

Result: UNVERIFIED (stub, no OpenAI key)

### luna output tokens

Result: UNVERIFIED (stub, no OpenAI key)

### luna cached prefix

Result: UNVERIFIED (stub, no OpenAI key)

### luna store: false accepted

Result: UNVERIFIED (stub, no OpenAI key)

### luna sufficient=false on the unanswerable question

Result: UNVERIFIED (stub, no OpenAI key)

### luna quote accuracy

Result: UNVERIFIED (stub, no OpenAI key)

### luna first content delta

Result: UNVERIFIED (stub, no OpenAI key)

### luna first sentence

Result: UNVERIFIED (stub, no OpenAI key)

### luna output rate

Result: UNVERIFIED (stub, no OpenAI key)

### luna full call p95

Result: UNVERIFIED (stub, no OpenAI key)

### luna full-answer estimate

Result: UNVERIFIED (stub, no OpenAI key)

### terra requests per minute

Result: UNVERIFIED (stub, no OpenAI key)

### luna requests per minute

Result: UNVERIFIED (stub, no OpenAI key)

## Rate limit

KONG_LLM_RATE_LIMIT_PER_MINUTE: TBD

The `/llm/*` limit is a loop guard, not a throttle (arch 6.5). The value is the larger of 600 and the highest requests per minute of the live tier (ASSUMPTION), and it must cover the ingest load. While it is TBD, E2-T5 uses 600.

## Fallback

No fallback started: nothing was measured (D5). On a live FAIL:

- terra first content delta: shorter quotes, or Keshav sets a new target
- first sentence after first delta: shorter quotes, or Keshav sets a new target
- terra output rate: cut output tokens (shorter quotes), or Keshav sets a new target
- terra full answer: cut output tokens (shorter quotes), or Keshav sets a new target
- rate tier: a higher tier (Keshav buys credit)
- strict-schema streaming: TBD: stop and report to the boss

## Command and sample

`poetry run python scripts/spikes/s_l1.py --out ../docs/spikes/S-L1.md`

Run from `backend/`. Sample for each model: 1 warm-up, 20 measured calls and 1 call with the unanswerable question.

## Notes

- The schema name `cited_answer` and the strict-mode form are ASSUMPTION until a live run accepts them; the form follows arch 12.4.
- Quote rule (ASSUMPTION): a quote counts when it is a substring of the cited passage after whitespace and case are normalized.
- Sample floor (ASSUMPTION): the first sentence, full answer and output rate rows need every call to succeed and a sample from at least 80% of the calls, since a `sufficient=false` reply holds no sentence; the first content delta row needs a sample from every call.
- The `x-ratelimit-limit-*` headers are read as per-minute values (ASSUMPTION).
- The Build tier passes the rate tier row on tokens, but its $500 monthly cap is too small for L1 (arch 12.15).
- The spike Kong asks for no `apikey`, and all four routes drop it before the upstream.
- Live run: `OPENAI_API_KEY=... bash scripts/spikes/s_k1/up.sh live`, then `env -u KONG_LLM_API_KEY poetry run python scripts/spikes/s_l1.py --live --out ../docs/spikes/S-L1.md`, then `bash scripts/spikes/s_k1/up.sh down`: until then any local process can spend the key.

Addendum S-L1 (2026-12-30): for ADR-057, not measured (stub, no OpenAI key). The arch defaults stand and the live run is open.
