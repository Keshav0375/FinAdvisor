# Spike S-V1: Voyage embed latency, dimension and free tier

Date: 2026-12-23. Ticket: E1-T1.

Threshold: dim 1024 accepted AND query-embed p95 <= 350 ms AND the S2 corpus plus eval queries fit the free tier.

Verdict: FAIL

The threshold is **not demonstrated because latency is unmeasured**. Voyage was not seen to be slow:
no request was timed. Dimension and free tier are met according to the docs only, not by a live call.

Fallback: latency (unproven) -> keep `voyage-4`, with the FTS-only `retrieval_degraded` path as the budget guard (arch 12.2 stage 5, 12.12). Dimension -> none, `EMBED_DIM` 1024 and `halfvec(1024)` stay. Free tier -> none.

## Command and sample

From `backend/`, run once on 2026-12-23 with the `VOYAGE_API_KEY` of the local `.env`:

```bash
VOYAGE_API_KEY="$(sed -n 's/^VOYAGE_API_KEY=//p' ../.env | tail -n 1 | sed -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/")" \
  poetry run python scripts/spikes/s_v1_voyage.py
```

The script reads only the environment; the command loads the key from the repo-root `.env` without
printing it. The shown command was tidied after the run of 2026-12-23, so it is not the literal command
that was run.

Output: `Voyage rejected the key: HTTPStatusError, HTTP 401` (exit 1, on the first request).
Raw sample size: 0 (planned: 50 query calls and one 64-text document batch).

## Threshold source

Arch `deep-dive/12-ai-system.md`, 12.2, stage 5 (columns: stage, p50 / p95 ms, failure handling):

> | 5 | answer-cache lookup in parallel with query embed (voyage-4, `input_type=query`) | 10 / 30 cache; 130 / 350 embed | hit: re-verify, stream stored answer, skip 6-12; Voyage 429/5xx: retry once (200 ms jitter), then FTS-only with `retrieval_degraded` |

Recorded conflict: ticket E1-T1 says p95 <= 150 ms. The arch gives 350 ms for the query embed and
wins (150 ms is the p95 of stage 6, hybrid SQL).

## Measurement 1: returned dimension, `input_type` query and document

Result: UNVERIFIED (docs only; the live call was rejected with HTTP 401): default 1024 dimensions, `output_dimension=1024` accepted.

Source: <https://docs.voyageai.com/docs/embeddings>, accessed 2026-12-23, `UNVERIFIED (docs only)`.

> `voyage-4-large`, `voyage-4`, `voyage-4-lite`, `voyage-3-large`, `voyage-3.5`, `voyage-3.5-lite`, and `voyage-code-3` support the following `output_dimension` values: 2048, 1024 (default), 512, and 256.

The page describes `input_type` (`query`, `document`) as a prompt prepended to the text; it lists no
separate dimension per input type.

## Measurement 2: query-embed latency (p50, p95) and 64-text document batch

Result: UNVERIFIED (the `VOYAGE_API_KEY` in `.env` was rejected on 2026-12-23: HTTPStatusError, HTTP 401; nothing was timed)

No latency figure exists for p50, p95 or the batch.

## Measurement 3: free-token allowance and tokens needed

Result: UNVERIFIED (docs only; no account to check): 200,000,000 free tokens; 1,281,600 tokens needed (computed).

Allowance and price: <https://docs.voyageai.com/docs/pricing>, accessed 2026-12-23,
`UNVERIFIED (docs only)`. `voyage-4` costs $0.06 per million tokens after the free tokens.

> The first 200 million tokens for `voyage-4-large`, `voyage-4`, `voyage-4-lite`, `voyage-context-4`, and `voyage-code-4`, or the first 50 million tokens for `voyage-finance-2`, and `voyage-law-2`are free for every account.

> Free token credits do not apply to Batch API usage.

Arithmetic (chunk size is the maximum; 40 tokens per query is an assumption, the figure in the
per-request cost table of arch `12-ai-system.md`):

| Item | Tokens |
|------|--------|
| S2 corpus: 2,500 chunks x 512 | 1,280,000 |
| One eval run: 40 queries x 40 | 1,600 |
| Total | 1,281,600 (0.64% of 200,000,000) |

Rate limits: <https://docs.voyageai.com/docs/rate-limits>, accessed 2026-12-23,
`UNVERIFIED (docs only)`. For `voyage-4` the table gives 8M tokens per minute and 2000 requests per
minute. These are Tier 1 limits: the 8M TPM figure needs a payment method on file.

> Tier 1 requires you add a payment method in the billing page for the appropriate organization in Voyage dashboard.

The page states no separate limits for an account without a payment method.

## Measurement 4: one dimension and space across the voyage-4 family

Result: UNVERIFIED (docs only; the live call was rejected with HTTP 401): `voyage-4-large`, `voyage-4` and `voyage-4-lite` each default to 1024 dimensions.

Source: <https://docs.voyageai.com/docs/embeddings>, accessed 2026-12-23, `UNVERIFIED (docs only)`.
The model table lists "1024 (default), 256, 512, 2048" for each of the three.

> All embeddings created with the 4 series are compatible with each other.

## Re-run with a real key

From `backend/`; `read -rs` keeps the key out of the shell history:

```bash
read -rs VOYAGE_API_KEY && export VOYAGE_API_KEY
poetry run python scripts/spikes/s_v1_voyage.py
```

Then put the measured dims, p50, p95, batch time and tokens in the `Result:` lines and recompute the
verdict. PASS needs dim 1024, p95 <= 350 ms and the free tier. The budget applies to the `api`
container, so note where the run was made: a laptop run includes the laptop's network path.
