# Spike S-K1: Kong 3.9.5 model egress without a licence

Date: 2026-12-30. Ticket: E2-T1.

Command: `env -u OPENAI_API_KEY bash backend/scripts/spikes/s_k1/run.sh`

Image: `kong:3.9.5`, digest `kong@sha256:f39e2df1b00f104c8c430f423e6753b669a901da7bb420803524dafdf6594683`.
DB-less, no licence. The upstream is `stub_openai.py`, so each result below shows what Kong does, not
what OpenAI does. No OpenAI key was used.

## Model egress

| question | command or check | result | fallback |
|---|---|---|---|
| `ai-proxy` chat SSE is not buffered | time from the first to the last `data:` line at the caller, stub events 500 ms apart | PASS: 1.51 s (needed 1.20 s) with `response_buffering: false`; 0.00 s with the default setting, so the setting is required | plain Kong service + request-transformer that adds the key (D4) |
| `response_format` passes through | 8 equal requests: the stub's parsed body against the sent body, values and key order; control request with `top_k` | FAIL: the values are equal, the key order is not: 0 of 8 requests reached the stub with `response_format` in the sent order, and `sufficient` was the first schema property in 4 of 8, so the order differs between equal requests; `top_k` was removed before the stub | plain Kong service + request-transformer that adds the key (D4) |
| `reasoning_effort` passes through | two requests, `none` and `low` | PASS: the stub got `none` and `low` | plain Kong service + request-transformer that adds the key (D4) |
| `stream_options` passes through, and the `usage` chunk comes back | stub body; the caller's `data:` payloads against the stub's, with the usage line whole and split in two writes | PASS: `include_usage` true at the stub; 6 of 6 payloads equal both times, `usage` chunk once, `[DONE]` last; no blank line after `data: [DONE]` | plain Kong service + request-transformer that adds the key (D4); if the field is still missing, price the call at its upper bound (D4) |
| `store: false` passes through | the stub's parsed body | PASS: the stub got `store` false | plain Kong service + request-transformer that adds the key (D4) |
| `route_type: preserve` with `upstream_path: /v1/embeddings` works | start without `upstream_url`, the stub answers as `api.openai.com`; raw bytes compared | PASS: the stub got `POST /v1/embeddings`, bytes equal, key added by Kong | plain Kong service + `request-transformer` that adds the key |
| `ai-proxy` body size default | chat bodies of exact sizes with no setting, the edge sizes sent 5 times in one write and 5 times headers first; then with `max_request_body_size` 1048576 and a 1 MB body buffer | PASS: schema default `8 * 1024`. No setting: the edge depends on client timing: 10000 bytes pass both ways; 10241 and 10800 pass in one write and get 400 when the headers go first; 11500 gets 400 both ways; 12288 and more get 400 `request body doesn't contain valid prompts`, stub not called. With both settings the limit is not the cap: 1048577 (with Content-Length and chunked) and 1310000 bytes reach the stub whole; 1330000 and 1500000 get the same 400. `preserve` with 1500000 bytes: status 200, the stub received all of them | set 1 MB (arch ASSUMPTION); if 1 MB still fails, plain Kong service + request-transformer that adds the key (D4) |
| The custom plugin loads (`KONG_PLUGINS=bundled,s-k1-hello`) and reads `usage` from a stream in `body_filter` | Kong log lines added by one stream, with the usage line whole and cut in two by the stub | PASS: one line for each, `s-k1 usage prompt_tokens=7351 completion_tokens=2467 cache_write_tokens=5813`; no plugin error line; the stream stayed unbuffered with the plugin on. On this route the check does not show that the plugin itself got the line in two pieces | the api reads usage itself and llm_ledger stays the spend truth; re-plan E2-T15 |
| `x-ratelimit-*` response headers (requests and tokens) come back to the caller | six header values at the caller, streamed and non-streamed | PASS: 6 of 6 as sent, both times | the shed ladder runs on 429 and `retry-after` only (arch 12.15) |
| `prompt_cache_options` and `prompt_cache_breakpoint` pass through | the two fields in the stub's parsed body | PASS: `prompt_cache_options` and the breakpoint on the last of 2 system content parts are both `{"mode": "explicit"}` | plain Kong service + request-transformer that adds the key (D4); if the field is still missing, price the call at its upper bound (D4) |
| `cache_write_tokens` comes back in `usage` | the value at the caller, streamed and non-streamed | PASS: 5813 streamed and 6199 non-streamed, as the stub sent; the non-streamed reply carries `X-Kong-LLM-Model: openai/gpt-6.1-terra` | plain Kong service + request-transformer that adds the key (D4); if the field is still missing, price the call at its upper bound (D4) |
| `upstream_url` (the `OPENAI_UPSTREAM_URL` test stub) redirects the `openai` provider, chat and `preserve` | start with `upstream_url`; paths the stub got | PASS: `/v1/chat/completions` and `/v1/embeddings`, both status 200 | plain Kong service + request-transformer that adds the key (D4) |
| The provider auth header can come from an env vault reference (`{vault://env/...}` holding `Bearer <key>`) | `Authorization` at the stub against a random value per run; the two config files | PASS: the stub saw the value on both routes; both files hold the reference and not the value | plain Kong service + request-transformer that adds the key (D4); the key is rendered into the config inside the Kong container at start |
| What `ai-proxy` does when the body's `model` is absent or differs, per route type | four small requests, and a 1500000 byte `preserve` body with another `model` | PASS for the small bodies: chat, absent: 200, the stub got `gpt-6.1-terra`. Chat, different: 400 `cannot use own model - must be: gpt-6.1-terra`, stub not called. `preserve`, absent: 200, the stub got no `model`. `preserve`, different: 400 `cannot use own model - must be: text-embedding-3-small`, stub not called. A large one is not refused: `preserve`, 1500000 bytes, different: 200, the stub got `text-embedding-3-large` | record only |

## Chat route fallbacks (measured, no row)

A third Kong start with `kong-fallback.yml`, both routes with `s-k1-hello`, the same stub. (a) is D4: a
plain service with `request-transformer` that adds the key. (b) is `ai-proxy` with `route_type: preserve`
and the vault key.

| point | (a) D4 route | (b) `preserve` chat route |
|---|---|---|
| raw body bytes at the stub, streamed and non-streamed | equal | equal |
| request body settings at this start | 1 MB body buffer (`KONG_NGINX_HTTP_CLIENT_BODY_BUFFER_SIZE=1m`) | the same buffer and `max_request_body_size` 1048576 on `ai-proxy` |
| SSE, first to last `data:` line (needed 1.20 s), small body | 1.50 s | 1.53 s |
| SSE, first to last `data:` line, 1500000 byte body (status 200, 6 `data:` lines, bytes equal) | 1.51 s | 0.00 s: the stream is held back |
| `data:` payloads and `usage` chunk | 6 of 6 equal, chunk once | 6 of 6 equal, chunk once |
| `s-k1-hello` usage lines per stream, line whole / cut by the stub | 1 / 1 | 1 / 1 |
| six `x-ratelimit-*` headers, streamed and non-streamed | 6 of 6 | 6 of 6 |
| `cache_write_tokens`, streamed / non-streamed | 5813 / 6199 | 5813 / 6199 |
| key | added, the caller's header replaced | added, the caller's header replaced |
| how the key is stored | in clear text in the config the container renders at start; not in the file in git | `header_value` stays the vault reference |
| no `model` | 200, the stub got none | 200, the stub got none |
| `model` `gpt-6-luna` | 200, passed on | 400 `cannot use own model - must be: gpt-6.1-terra` |
| `model` `gpt-6-luna`, 1500000 bytes | 200, passed on | 200, passed on |

The usage lines 1 / 1 hold for an upstream that does not compress: with a gzip stub, seen in review and
not printed by `run.sh`, (b) logged none for any caller and (a) none for a caller that asks for gzip.

## ADR-054 addendum

Addendum S-K1 (2026-12-30): 13 of 14 checks PASS and 1 is FAIL, against a stub upstream. Failed and changed items:

- FAIL `response_format` passes through: the `llm/v1/chat` route does not keep the key order (0 of 8 equal requests as sent; `sufficient` first in 4 of 8), and arch 12.4 needs `sufficient` first. Fallback: plain Kong service + request-transformer that adds the key (D4). Re-plan the chat routes.
- Chat fallbacks: the D4 route and `ai-proxy` `route_type: preserve` both kept the body bytes, the `usage` chunk, the six `x-ratelimit-*` headers and `cache_write_tokens`. The unbuffered stream is not equal: with a 1 MB body buffer on both and `max_request_body_size` 1048576 on `preserve`, `preserve` streams only for a body Kong can read, D4 at every measured size (1500000 bytes: D4 1.51 s, `preserve` 0.00 s, status 200 and no error on both). The reason, read in the 3.9.5 source: an unreadable body is an empty table (`llm/plugin/ctx.lua:166-170`), so Kong sees no `stream` and buffers the reply (`llm/plugin/shared-filters/normalize-request.lua:133-149`). Seen in review and not printed by `run.sh`: with both settings 1310000 bytes streamed and 1330000 did not; with neither, 12000 bytes did not. Neither route enforces a body size: 1500000 bytes reach the upstream on both, status 200. D4 passes any `model` on and holds the key in clear text inside the Kong container; `preserve` keeps the vault reference and refuses another `model` only in a small body. D4 stays the recorded fallback; the re-plan chooses.
- Body limit on chat: with no setting the edge depends on client timing (10241 and 10800 bytes pass or get 400 by how they are written), and the error is 400 `request body doesn't contain valid prompts`, not a size error. With 1048576 and a 1 MB buffer the cap is not 1 MB: 1310000 bytes pass and 1330000 get the 400. The limit does not act on a body held in the buffer (reason read in the 3.9.5 source, `pdk/request.lua:719-738`: only a body nginx wrote to a file is checked). These two sizes had a Content-Length: chunked, 1100000 and 1310000 bytes get the 400 (seen in review, not printed by `run.sh`).
- Body limit on `preserve`: not enforced. A 1500000 byte embeddings body reached the upstream whole, status 200, and with another `model` it was passed on with Kong's key. `/llm/embeddings` needs its own size cap.
- Another `model` is refused with 400 on the `llm/v1/chat` route, and on `preserve` only for a body Kong can read. Without `model`, chat adds the configured name and `preserve` forwards the body without one.
- The `llm/v1/chat` stream ends with `data: [DONE]` and no blank line after it.

Result: FinAdvisor `docs/spikes/S-K1.md`.
