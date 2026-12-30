# Spike S-K1: Kong 3.9.5 model egress without a licence

Date: 2026-12-30. Ticket: E2-T1.

Command: `env -u OPENAI_API_KEY bash backend/scripts/spikes/s_k1/run.sh`

Image: `kong:3.9.5`, digest `kong@sha256:f39e2df1b00f104c8c430f423e6753b669a901da7bb420803524dafdf6594683`.
DB-less, no licence. The upstream is `stub_openai.py`, so each result below shows what Kong does, not
what OpenAI does. No OpenAI key was used.

## Model egress

| question | command or check | result | fallback |
|---|---|---|---|
| `ai-proxy` chat SSE is not buffered | time from the first to the last `data:` line at the caller, stub events 500 ms apart | PASS: 1.47 s (needed 1.20 s) with `response_buffering: false`; 0.00 s with the default setting, so the setting is required | plain Kong service + request-transformer that adds the key (D4) |
| `response_format` passes through | the stub's parsed body against the sent body; control request with `top_k` | PASS: `response_format` and the whole body equal; `top_k` was removed before the stub | plain Kong service + request-transformer that adds the key (D4) |
| `reasoning_effort` passes through | two requests, `none` and `low` | PASS: the stub got `none` and `low` | plain Kong service + request-transformer that adds the key (D4) |
| `stream_options` passes through, and the `usage` chunk comes back | stub body; the caller's `data:` payloads against the stub's, with the usage line whole and split in two writes | PASS: `include_usage` true at the stub; 6 of 6 payloads equal both times, `usage` chunk once, `[DONE]` last; no blank line after `data: [DONE]` | plain Kong service + request-transformer that adds the key (D4); if the field is still missing, price the call at its upper bound (D4) |
| `store: false` passes through | the stub's parsed body | PASS: the stub got `store` false | plain Kong service + request-transformer that adds the key (D4) |
| `route_type: preserve` with `upstream_path: /v1/embeddings` works | start without `upstream_url`, the stub answers as `api.openai.com`; raw bytes compared | PASS: the stub got `POST /v1/embeddings`, bytes equal, key added by Kong | plain Kong service + `request-transformer` that adds the key |
| `ai-proxy` body size default | chat bodies of exact sizes with no setting, then with `max_request_body_size` 1048576 and a 1 MB body buffer | PASS: schema default `8 * 1024`. No setting: 4096, 8193 and 10241 bytes pass; 12288, 16384, 20480 and 1100000 get 400 `request body doesn't contain valid prompts`, stub not called. With 1 MB: 1048576 passes whole; 1048577 also passes, with Content-Length and chunked; 1500000 gets the same 400. `preserve` with 1500000 bytes: status 200, the stub received all 1500000 bytes | set 1 MB (arch ASSUMPTION); if 1 MB still fails, plain Kong service + request-transformer that adds the key (D4) |
| The custom plugin loads (`KONG_PLUGINS=bundled,s-k1-hello`) and reads `usage` from a stream in `body_filter` | Kong log lines added by one stream | PASS: one line, `s-k1 usage prompt_tokens=7351 completion_tokens=2467 cache_write_tokens=5813`; no plugin error line; the stream stayed unbuffered with the plugin on | the api reads usage itself and llm_ledger stays the spend truth; re-plan E2-T15 |
| `x-ratelimit-*` response headers (requests and tokens) come back to the caller | six header values at the caller, streamed and non-streamed | PASS: 6 of 6 as sent, both times | the shed ladder runs on 429 and `retry-after` only (arch 12.15) |
| `prompt_cache_options` and `prompt_cache_breakpoint` pass through | the two fields in the stub's parsed body | PASS: `prompt_cache_options` and the breakpoint on the last of 2 system content parts are both `{"mode": "explicit"}` | plain Kong service + request-transformer that adds the key (D4); if the field is still missing, price the call at its upper bound (D4) |
| `cache_write_tokens` comes back in `usage` | the value at the caller, streamed and non-streamed | PASS: 5813 streamed and 6199 non-streamed, as the stub sent; the non-streamed reply carries `X-Kong-LLM-Model: openai/gpt-6.1-terra` | plain Kong service + request-transformer that adds the key (D4); if the field is still missing, price the call at its upper bound (D4) |
| `upstream_url` (the `OPENAI_UPSTREAM_URL` test stub) redirects the `openai` provider, chat and `preserve` | start with `upstream_url`; paths the stub got | PASS: `/v1/chat/completions` and `/v1/embeddings`, both status 200 | plain Kong service + request-transformer that adds the key (D4) |
| The provider auth header can come from an env vault reference (`{vault://env/...}` holding `Bearer <key>`) | `Authorization` at the stub against a random value per run; the two config files | PASS: the stub saw the value on both routes; both files hold the reference and not the value | plain Kong service + request-transformer that adds the key (D4); the key is rendered into the config inside the Kong container at start |
| What `ai-proxy` does when the body's `model` is absent or differs, per route type | four requests | PASS: chat, absent: 200, the stub got `gpt-6.1-terra`. Chat, different: 400 `cannot use own model - must be: gpt-6.1-terra`, stub not called. `preserve`, absent: 200, the stub got no `model`. `preserve`, different: 400 `cannot use own model - must be: text-embedding-3-small`, stub not called | record only |

## ADR-054 addendum

Addendum S-K1 (2026-12-30): all 14 checks PASS against a stub upstream; no fallback applies. Changed items:

- Body limit on chat: the schema default is `8 * 1024`, yet with no setting 10241 bytes passed; 12288 got 400 `request body doesn't contain valid prompts`, not a size error. With 1048576 and a 1 MB buffer it is not an exact cap: 1048577 bytes passed, 1500000 got the 400.
- Body limit on `preserve`: not applied. A 1500000 byte embeddings body reached the upstream whole, status 200.
- A body with another `model` is refused with 400 on the chat and the `preserve` route. Without `model`, chat adds the configured name and `preserve` forwards the body without one.
- The chat stream ends with `data: [DONE]` and no blank line after it.

Result: FinAdvisor `docs/spikes/S-K1.md`.
